"""Tests for the Pacific Power coordinator."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.pacific_power.api import (
    AccountInfo,
    DailyUsage,
    HourlyUsage,
    PacificPowerApiError,
    PacificPowerAuthError,
    PacificPowerConnectionError,
)
from custom_components.pacific_power.const import (
    CONF_COST_ENTITY,
    CONF_COST_PER_KWH,
    CONF_SERVICE_LABEL,
    CONF_STAT_KEY,
)
from custom_components.pacific_power.coordinator import (
    CONSECUTIVE_FAILURES_FOR_REPAIR,
    INITIAL_HISTORY_DAYS,
    PacificPowerCoordinator,
    PacificPowerData,
    _make_stat_id,
    _slugify,
)

from .conftest import (
    _ConfigEntryAuthFailed,
    _UpdateFailed,
    mock_async_add_external_statistics,
    mock_async_create_issue,
    mock_async_delete_issue,
    mock_get_last_statistics,
    mock_state_changes_during_period,
    mock_statistics_during_period,
)


# ---- Helpers ----


def _make_coordinator(hass, entry):
    return PacificPowerCoordinator(hass, entry)


def _make_mock_api(
    accounts=None,
    is_ami=False,
    daily=None,
    hourly=None,
    auth_error=False,
    conn_error=False,
    api_error=False,
):
    api = AsyncMock()
    api.async_start = AsyncMock()
    api.async_stop = AsyncMock()
    if auth_error:
        api.async_login = AsyncMock(side_effect=PacificPowerAuthError("bad creds"))
    elif conn_error:
        api.async_login = AsyncMock(side_effect=PacificPowerConnectionError("timeout"))
    elif api_error:
        api.async_login = AsyncMock(side_effect=PacificPowerApiError("server error"))
    else:
        api.async_login = AsyncMock()
    api.async_get_user_info = AsyncMock(return_value={"webUserId": "user123"})
    api.async_get_accounts = AsyncMock(return_value=accounts or [])
    api.async_is_ami_meter = AsyncMock(return_value=is_ami)
    api.async_get_daily_usage = AsyncMock(return_value=daily or [])
    api.async_get_hourly_usage = AsyncMock(return_value=hourly or [])
    return api


# ---- Unit tests for helper functions ----


class TestSlugify:
    def test_lowercase(self):
        assert _slugify("ABC") == "abc"

    def test_replaces_special_chars(self):
        assert _slugify("a-b.c") == "a_b_c"

    def test_strips_leading_trailing_underscores(self):
        assert _slugify("__hello__") == "hello"

    def test_numbers_preserved(self):
        assert _slugify("12345_001") == "12345_001"


class TestMakeStatId:
    def test_basic(self, mock_account):
        result = _make_stat_id("12345_001")
        assert result == "pacific_power:12345_001_energy_consumption"

    def test_special_chars_in_idn(self):
        acct = AccountInfo(
            customer_idn="ABC-123",
            account_sequence="X.Y",
            agreement_sequence="01",
            address="test",
        )
        result = _make_stat_id(f"{acct.customer_idn}_{acct.account_sequence}")
        assert result == "pacific_power:abc_123_x_y_energy_consumption"


# ---- Coordinator constructor ----


class TestCoordinatorInit:
    def test_sets_account_from_entry(self, mock_hass, mock_entry):
        coord = _make_coordinator(mock_hass, mock_entry)
        assert coord._account.customer_idn == "12345"
        assert coord._account.account_sequence == "001"
        assert coord._account.agreement_sequence == "01"
        assert coord._account.address == "123 Main St"

    def test_initial_state(self, mock_hass, mock_entry):
        coord = _make_coordinator(mock_hass, mock_entry)
        assert coord._last_data_received is None
        assert coord._consecutive_failures == 0
        assert coord.data is None


# ---- _async_update_data ----


class TestAsyncUpdateData:
    @pytest.mark.asyncio
    async def test_success_daily(self, mock_hass, mock_entry, mock_account):
        daily = [
            DailyUsage(date="2025-08-01", kwh=10.0),
            DailyUsage(date="2025-08-02", kwh=20.0),
        ]
        api = _make_mock_api(accounts=[mock_account], daily=daily)
        mock_get_last_statistics.return_value = {}
        mock_statistics_during_period.return_value = {}

        coord = _make_coordinator(mock_hass, mock_entry)
        with patch(
            "custom_components.pacific_power.coordinator.PacificPowerApi",
            return_value=api,
        ):
            result = await coord._async_update_data()

        assert isinstance(result, PacificPowerData)
        assert result.account.customer_idn == "12345"
        assert result.last_updated is not None
        api.async_start.assert_awaited_once()
        api.async_stop.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_success_hourly_ami(self, mock_hass, mock_entry, mock_account):
        hourly = [
            HourlyUsage(date="2025-08-01", time="0:00", kwh=1.0),
            HourlyUsage(date="2025-08-01", time="1:00", kwh=2.0),
        ]
        mock_account.site_idn = 100
        api = _make_mock_api(accounts=[mock_account], is_ami=True, hourly=hourly)
        mock_get_last_statistics.return_value = {}
        mock_statistics_during_period.return_value = {}

        coord = _make_coordinator(mock_hass, mock_entry)
        with patch(
            "custom_components.pacific_power.coordinator.PacificPowerApi",
            return_value=api,
        ):
            result = await coord._async_update_data()

        assert isinstance(result, PacificPowerData)
        api.async_is_ami_meter.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_auth_error_raises(self, mock_hass, mock_entry):
        api = _make_mock_api(auth_error=True)
        coord = _make_coordinator(mock_hass, mock_entry)
        with (
            patch(
                "custom_components.pacific_power.coordinator.PacificPowerApi",
                return_value=api,
            ),
            pytest.raises(_ConfigEntryAuthFailed),
        ):
            await coord._async_update_data()
        api.async_stop.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_connection_error_raises(self, mock_hass, mock_entry):
        api = _make_mock_api(conn_error=True)
        coord = _make_coordinator(mock_hass, mock_entry)
        with (
            patch(
                "custom_components.pacific_power.coordinator.PacificPowerApi",
                return_value=api,
            ),
            pytest.raises(_UpdateFailed),
        ):
            await coord._async_update_data()

    @pytest.mark.asyncio
    async def test_api_error_raises(self, mock_hass, mock_entry):
        api = _make_mock_api(api_error=True)
        coord = _make_coordinator(mock_hass, mock_entry)
        with (
            patch(
                "custom_components.pacific_power.coordinator.PacificPowerApi",
                return_value=api,
            ),
            pytest.raises(_UpdateFailed),
        ):
            await coord._async_update_data()

    @pytest.mark.asyncio
    async def test_always_stops_api_on_error(self, mock_hass, mock_entry):
        api = _make_mock_api(auth_error=True)
        coord = _make_coordinator(mock_hass, mock_entry)
        with (
            patch(
                "custom_components.pacific_power.coordinator.PacificPowerApi",
                return_value=api,
            ),
            pytest.raises(_ConfigEntryAuthFailed),
        ):
            await coord._async_update_data()
        api.async_stop.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_updates_site_idn_from_accounts(self, mock_hass, mock_entry, mock_account):
        fresh_account = AccountInfo(
            customer_idn="12345",
            account_sequence="001",
            agreement_sequence="01",
            address="123 Main St",
            site_idn=999,
            service_sequence=42,
        )
        api = _make_mock_api(accounts=[fresh_account])
        mock_get_last_statistics.return_value = {}
        mock_statistics_during_period.return_value = {}

        coord = _make_coordinator(mock_hass, mock_entry)
        with patch(
            "custom_components.pacific_power.coordinator.PacificPowerApi",
            return_value=api,
        ):
            await coord._async_update_data()

        assert coord._account.site_idn == 999
        assert coord._account.service_sequence == 42


# ---- Consecutive failure tracking and repair issues ----


class TestRepairIssues:
    @pytest.mark.asyncio
    async def test_no_repair_before_threshold(self, mock_hass, mock_entry):
        api = _make_mock_api(conn_error=True)
        coord = _make_coordinator(mock_hass, mock_entry)
        mock_async_create_issue.reset_mock()

        for _ in range(CONSECUTIVE_FAILURES_FOR_REPAIR - 1):
            with (
                patch(
                    "custom_components.pacific_power.coordinator.PacificPowerApi",
                    return_value=_make_mock_api(conn_error=True),
                ),
                pytest.raises(_UpdateFailed),
            ):
                await coord._async_update_data()

        mock_async_create_issue.assert_not_called()

    @pytest.mark.asyncio
    async def test_repair_created_at_threshold(self, mock_hass, mock_entry):
        coord = _make_coordinator(mock_hass, mock_entry)
        mock_async_create_issue.reset_mock()

        for _ in range(CONSECUTIVE_FAILURES_FOR_REPAIR):
            with (
                patch(
                    "custom_components.pacific_power.coordinator.PacificPowerApi",
                    return_value=_make_mock_api(conn_error=True),
                ),
                pytest.raises(_UpdateFailed),
            ):
                await coord._async_update_data()

        mock_async_create_issue.assert_called_once()

    @pytest.mark.asyncio
    async def test_repair_cleared_on_success(self, mock_hass, mock_entry, mock_account):
        coord = _make_coordinator(mock_hass, mock_entry)
        mock_async_delete_issue.reset_mock()
        mock_get_last_statistics.return_value = {}
        mock_statistics_during_period.return_value = {}

        api = _make_mock_api(accounts=[mock_account])
        with patch(
            "custom_components.pacific_power.coordinator.PacificPowerApi",
            return_value=api,
        ):
            await coord._async_update_data()

        mock_async_delete_issue.assert_called_once()
        assert coord._consecutive_failures == 0

    @pytest.mark.asyncio
    async def test_failure_counter_increments(self, mock_hass, mock_entry):
        coord = _make_coordinator(mock_hass, mock_entry)
        for i in range(3):
            with (
                patch(
                    "custom_components.pacific_power.coordinator.PacificPowerApi",
                    return_value=_make_mock_api(conn_error=True),
                ),
                pytest.raises(_UpdateFailed),
            ):
                await coord._async_update_data()
        assert coord._consecutive_failures == 3


# ---- _fetch_daily ----


class TestFetchDaily:
    @pytest.mark.asyncio
    async def test_no_readings_returns_none(self, mock_hass, mock_entry):
        api = _make_mock_api()
        mock_get_last_statistics.return_value = {}
        mock_statistics_during_period.return_value = {}
        coord = _make_coordinator(mock_hass, mock_entry)
        result = await coord._fetch_daily(api)
        assert result is None

    @pytest.mark.asyncio
    async def test_skips_negative_kwh(self, mock_hass, mock_entry):
        readings = [
            DailyUsage(date="2025-08-01", kwh=10.0),
            DailyUsage(date="2025-08-02", kwh=-5.0),
            DailyUsage(date="2025-08-03", kwh=15.0),
        ]
        api = AsyncMock()
        api.async_get_daily_usage = AsyncMock(
            side_effect=[readings] + [[] for _ in range(12)]
        )
        mock_get_last_statistics.return_value = {}
        mock_statistics_during_period.return_value = {}
        mock_async_add_external_statistics.reset_mock()

        coord = _make_coordinator(mock_hass, mock_entry)
        result = await coord._fetch_daily(api)

        assert result is not None
        call_args = mock_async_add_external_statistics.call_args
        stats = call_args[0][2]
        assert len(stats) == 2
        assert stats[0]["state"] == 10.0
        assert stats[1]["state"] == 15.0
        assert stats[1]["sum"] == 25.0

    @pytest.mark.asyncio
    async def test_per_month_api_error_continues(self, mock_hass, mock_entry):
        """A single month's API error should not discard other months."""
        good_readings = [DailyUsage(date="2025-09-15", kwh=12.0)]
        api = AsyncMock()
        api.async_get_daily_usage = AsyncMock(
            side_effect=[
                PacificPowerApiError("server hiccup"),
                good_readings,
            ]
            + [[] for _ in range(12)]
        )
        mock_get_last_statistics.return_value = {}
        mock_statistics_during_period.return_value = {}
        mock_async_add_external_statistics.reset_mock()

        coord = _make_coordinator(mock_hass, mock_entry)
        result = await coord._fetch_daily(api)

        assert result is not None
        call_args = mock_async_add_external_statistics.call_args
        stats = call_args[0][2]
        assert len(stats) == 1
        assert stats[0]["state"] == 12.0

    @pytest.mark.asyncio
    async def test_dates_are_not_shifted(self, mock_hass, mock_entry):
        """usagePeriodEndDate is the usage day itself, so stats start on it."""
        readings = [DailyUsage(date="2025-08-02", kwh=10.0)]
        api = AsyncMock()
        api.async_get_daily_usage = AsyncMock(
            side_effect=[readings] + [[] for _ in range(12)]
        )
        mock_get_last_statistics.return_value = {}
        mock_statistics_during_period.return_value = {}
        mock_async_add_external_statistics.reset_mock()

        coord = _make_coordinator(mock_hass, mock_entry)
        await coord._fetch_daily(api)

        stats = mock_async_add_external_statistics.call_args[0][2]
        assert stats[0]["start"].day == 2


# ---- _fetch_hourly ----


class TestFetchHourly:
    @pytest.mark.asyncio
    async def test_deduplicates_readings(self, mock_hass, mock_entry):
        api = AsyncMock()
        api.async_get_hourly_usage = AsyncMock(
            return_value=[
                HourlyUsage(date="2025-08-01", time="0:00", kwh=1.0),
                HourlyUsage(date="2025-08-01", time="0:00", kwh=1.5),
                HourlyUsage(date="2025-08-01", time="1:00", kwh=2.0),
            ]
        )
        mock_get_last_statistics.return_value = {}
        mock_statistics_during_period.return_value = {}
        mock_async_add_external_statistics.reset_mock()

        coord = _make_coordinator(mock_hass, mock_entry)
        result = await coord._fetch_hourly(api)

        assert result is not None
        call_args = mock_async_add_external_statistics.call_args
        stats = call_args[0][2]
        assert len(stats) == 2
        assert stats[0]["state"] == 1.5
        assert stats[0]["sum"] == 1.5
        assert stats[1]["state"] == 2.0
        assert stats[1]["sum"] == 3.5

    @pytest.mark.asyncio
    async def test_no_readings_returns_none(self, mock_hass, mock_entry):
        api = AsyncMock()
        api.async_get_hourly_usage = AsyncMock(side_effect=PacificPowerApiError("none"))
        mock_get_last_statistics.return_value = {}
        mock_statistics_during_period.return_value = {}

        coord = _make_coordinator(mock_hass, mock_entry)
        result = await coord._fetch_hourly(api)
        assert result is None

    @pytest.mark.asyncio
    async def test_skips_negative_kwh(self, mock_hass, mock_entry):
        api = AsyncMock()
        api.async_get_hourly_usage = AsyncMock(
            return_value=[
                HourlyUsage(date="2025-08-01", time="0:00", kwh=1.0),
                HourlyUsage(date="2025-08-01", time="1:00", kwh=-0.5),
                HourlyUsage(date="2025-08-01", time="2:00", kwh=2.0),
            ]
        )
        mock_get_last_statistics.return_value = {}
        mock_statistics_during_period.return_value = {}
        mock_async_add_external_statistics.reset_mock()

        coord = _make_coordinator(mock_hass, mock_entry)
        result = await coord._fetch_hourly(api)

        call_args = mock_async_add_external_statistics.call_args
        stats = call_args[0][2]
        assert len(stats) == 2
        assert stats[0]["sum"] == 1.0
        assert stats[1]["sum"] == 3.0

    @pytest.mark.asyncio
    async def test_shifts_times_back_one_hour(self, mock_hass, mock_entry):
        """readTime is hour-ending, so stats shift back one hour."""
        api = AsyncMock()
        api.async_get_hourly_usage = AsyncMock(
            return_value=[
                HourlyUsage(date="2025-08-01", time="1:00", kwh=3.0),
            ]
        )
        mock_get_last_statistics.return_value = {}
        mock_statistics_during_period.return_value = {}
        mock_async_add_external_statistics.reset_mock()

        coord = _make_coordinator(mock_hass, mock_entry)
        await coord._fetch_hourly(api)

        stats = mock_async_add_external_statistics.call_args[0][2]
        assert stats[0]["start"].hour == 0


# ---- _make_metadata ----


class TestMakeMetadata:
    def test_pacific_power(self, mock_hass, mock_entry):
        coord = _make_coordinator(mock_hass, mock_entry)
        meta = coord._make_metadata("pacific_power:test_stat")
        assert meta["name"] == "Pacific Power 123 Main St"
        assert meta["statistic_id"] == "pacific_power:test_stat"
        assert meta["unit_of_measurement"] == "kWh"

    def test_rocky_mountain(self, mock_hass, mock_entry):
        mock_entry.data["utility"] = "rocky_mountain_power"
        coord = _make_coordinator(mock_hass, mock_entry)
        meta = coord._make_metadata("pacific_power:test_stat")
        assert meta["name"] == "Rocky Mountain Power 123 Main St"


# ---- _get_last_stat ----


class TestFetchStart:
    @pytest.mark.asyncio
    async def test_no_existing_stats(self, mock_hass, mock_entry):
        mock_get_last_statistics.return_value = {}
        coord = _make_coordinator(mock_hass, mock_entry)
        start = await coord._fetch_start(30)
        assert (datetime.now(UTC) - start).days <= INITIAL_HISTORY_DAYS + 1

    @pytest.mark.asyncio
    async def test_with_existing_stats(self, mock_hass, mock_entry):
        ts = datetime(2025, 8, 1, 12, 0, tzinfo=UTC).timestamp()
        stat_id = "pacific_power:12345_001_energy_consumption"
        mock_get_last_statistics.return_value = {
            stat_id: [{"start": ts}]
        }
        coord = _make_coordinator(mock_hass, mock_entry)
        start = await coord._fetch_start(30)
        expected = datetime(2025, 8, 1, 12, 0, tzinfo=UTC) - timedelta(days=30)
        assert start == expected
        mock_get_last_statistics.return_value = {}


class TestSumBefore:
    @pytest.mark.asyncio
    async def test_no_existing_stats(self, mock_hass, mock_entry):
        mock_statistics_during_period.return_value = {}
        coord = _make_coordinator(mock_hass, mock_entry)
        result = await coord._sum_before("test_id", datetime(2025, 8, 1, tzinfo=UTC))
        assert result == 0.0

    @pytest.mark.asyncio
    async def test_row_at_first_start(self, mock_hass, mock_entry):
        first = datetime(2025, 8, 1, tzinfo=UTC)
        mock_statistics_during_period.return_value = {
            "test_id": [{"start": first.timestamp(), "sum": 100.0, "state": 5.0}]
        }
        coord = _make_coordinator(mock_hass, mock_entry)
        result = await coord._sum_before("test_id", first)
        assert result == 95.0
        mock_statistics_during_period.return_value = {}

    @pytest.mark.asyncio
    async def test_row_before_first_start(self, mock_hass, mock_entry):
        first = datetime(2025, 8, 10, tzinfo=UTC)
        before = datetime(2025, 8, 9, tzinfo=UTC)
        call_count = [0]

        def _side_effect(*args, **kwargs):
            call_count[0] += 1
            if call_count[0] == 1:
                return {}
            return {"test_id": [{"start": before.timestamp(), "sum": 80.0}]}

        mock_statistics_during_period.side_effect = _side_effect
        coord = _make_coordinator(mock_hass, mock_entry)
        result = await coord._sum_before("test_id", first)
        assert result == 80.0
        mock_statistics_during_period.side_effect = None
        mock_statistics_during_period.return_value = {}


# ---- Cost statistics ----


class TestCostStatistics:
    def test_make_stat_id_with_kind(self, mock_account):
        assert _make_stat_id("12345_001", "energy_cost") == (
            "pacific_power:12345_001_energy_cost"
        )

    @pytest.mark.asyncio
    async def test_no_cost_stat_when_rate_unset(self, mock_hass, mock_entry):
        mock_statistics_during_period.return_value = {}
        mock_async_add_external_statistics.reset_mock()

        coord = _make_coordinator(mock_hass, mock_entry)
        await coord._insert_statistics([(datetime(2025, 8, 1, tzinfo=UTC), 10.0)])

        assert mock_async_add_external_statistics.call_count == 1

    @pytest.mark.asyncio
    async def test_no_cost_stat_when_rate_zero(self, mock_hass, mock_entry):
        mock_entry.options = {CONF_COST_PER_KWH: 0}
        mock_statistics_during_period.return_value = {}
        mock_async_add_external_statistics.reset_mock()

        coord = _make_coordinator(mock_hass, mock_entry)
        await coord._insert_statistics([(datetime(2025, 8, 1, tzinfo=UTC), 10.0)])

        assert mock_async_add_external_statistics.call_count == 1

    @pytest.mark.asyncio
    async def test_cost_stat_inserted_when_rate_set(self, mock_hass, mock_entry):
        mock_entry.options = {CONF_COST_PER_KWH: 0.25}
        mock_statistics_during_period.return_value = {}
        mock_async_add_external_statistics.reset_mock()

        coord = _make_coordinator(mock_hass, mock_entry)
        await coord._insert_statistics(
            [
                (datetime(2025, 8, 1, 0, tzinfo=UTC), 10.0),
                (datetime(2025, 8, 1, 1, tzinfo=UTC), 4.0),
            ]
        )

        assert mock_async_add_external_statistics.call_count == 2
        calls = mock_async_add_external_statistics.call_args_list
        usage_meta, usage_stats = calls[0][0][1], calls[0][0][2]
        cost_meta, cost_stats = calls[1][0][1], calls[1][0][2]

        assert (
            usage_meta["statistic_id"] == "pacific_power:12345_001_energy_consumption"
        )
        assert cost_meta["statistic_id"] == "pacific_power:12345_001_energy_cost"
        assert cost_meta["name"] == "Pacific Power 123 Main St Cost"
        assert cost_meta["has_sum"] is True
        assert cost_meta["unit_of_measurement"] is None
        assert [s["state"] for s in cost_stats] == [2.5, 1.0]
        assert [s["sum"] for s in cost_stats] == [2.5, 3.5]
        assert [s["start"] for s in cost_stats] == [s["start"] for s in usage_stats]

    @pytest.mark.asyncio
    async def test_cost_sum_seeded_from_its_own_series(self, mock_hass, mock_entry):
        """The cost sum continues the cost statistic, not the kWh one."""
        mock_entry.options = {CONF_COST_PER_KWH: 0.5}
        first = datetime(2025, 8, 1, tzinfo=UTC)

        def _lookup(hass, start, end, stat_ids, *args):
            stat_id = next(iter(stat_ids))
            if stat_id.endswith("_energy_cost"):
                row = {"start": first.timestamp(), "sum": 50.0, "state": 5.0}
            else:
                row = {"start": first.timestamp(), "sum": 100.0, "state": 10.0}
            return {stat_id: [row]}

        mock_statistics_during_period.side_effect = _lookup
        mock_async_add_external_statistics.reset_mock()

        coord = _make_coordinator(mock_hass, mock_entry)
        await coord._insert_statistics([(first, 10.0)])

        mock_statistics_during_period.side_effect = None
        mock_statistics_during_period.return_value = {}

        calls = mock_async_add_external_statistics.call_args_list
        assert calls[0][0][2][0]["sum"] == 100.0  # (100 - 10) + 10
        assert calls[1][0][2][0]["sum"] == 50.0  # (50 - 5) + 10 * 0.5


# ---- Grid return statistics ----


RETURNED_ID = "pacific_power:12345_001_energy_returned"


def _returned_calls():
    return [
        c[0]
        for c in mock_async_add_external_statistics.call_args_list
        if c[0][1]["statistic_id"] == RETURNED_ID
    ]


class TestReturnedStatistics:
    @pytest.fixture(autouse=True)
    def _reset(self):
        mock_get_last_statistics.return_value = {}
        mock_statistics_during_period.return_value = {}
        mock_async_add_external_statistics.reset_mock()

    @pytest.mark.asyncio
    async def test_daily_meter_inserts_returned(self, mock_hass, mock_entry):
        mock_entry.options = {CONF_COST_PER_KWH: 0.25}
        daily = [
            DailyUsage(date="2025-08-02", kwh=29.8, returned_kwh=28.32),
            DailyUsage(date="2025-08-03", kwh=10.0, returned_kwh=0.0),
        ]
        coord = _make_coordinator(mock_hass, mock_entry)
        await coord._fetch_daily(_make_mock_api(daily=daily))

        calls = _returned_calls()
        assert len(calls) == 1
        meta, stats = calls[0][1], calls[0][2]
        assert meta["name"] == "Pacific Power 123 Main St Grid Return"
        assert meta["unit_of_measurement"] == "kWh"
        assert [s["state"] for s in stats] == [28.32, 0.0]
        assert [s["sum"] for s in stats] == [28.32, 28.32]
        # Labeled with the day it happened, like consumption
        assert stats[0]["start"].date() == datetime(2025, 8, 2).date()
        # Consumption and its cost are still inserted; export gets no cost
        assert mock_async_add_external_statistics.call_count == 3

    @pytest.mark.asyncio
    async def test_no_returned_stat_without_export(self, mock_hass, mock_entry):
        daily = [
            DailyUsage(date="2025-08-02", kwh=10.0, returned_kwh=0.0),
            DailyUsage(date="2025-08-03", kwh=12.0),
        ]
        coord = _make_coordinator(mock_hass, mock_entry)
        await coord._fetch_daily(_make_mock_api(daily=daily))

        assert _returned_calls() == []
        assert mock_async_add_external_statistics.call_count == 1

    @pytest.mark.asyncio
    async def test_zero_export_continues_existing_series(self, mock_hass, mock_entry):
        def _last(hass, n, stat_id, *args):
            if stat_id == RETURNED_ID:
                return {stat_id: [{"start": datetime(2025, 8, 1, tzinfo=UTC).timestamp()}]}
            return {}

        mock_get_last_statistics.side_effect = _last
        try:
            daily = [DailyUsage(date="2025-08-02", kwh=10.0, returned_kwh=0.0)]
            coord = _make_coordinator(mock_hass, mock_entry)
            await coord._fetch_daily(_make_mock_api(daily=daily))
        finally:
            mock_get_last_statistics.side_effect = None

        calls = _returned_calls()
        assert len(calls) == 1
        assert [s["state"] for s in calls[0][2]] == [0.0]

    @pytest.mark.asyncio
    async def test_skips_negative_returned(self, mock_hass, mock_entry):
        daily = [
            DailyUsage(date="2025-08-02", kwh=10.0, returned_kwh=-1.0),
            DailyUsage(date="2025-08-03", kwh=10.0, returned_kwh=5.0),
        ]
        coord = _make_coordinator(mock_hass, mock_entry)
        await coord._fetch_daily(_make_mock_api(daily=daily))

        assert [s["state"] for s in _returned_calls()[0][2]] == [5.0]

    @pytest.mark.asyncio
    async def test_ami_meter_fetches_daily_for_returned(
        self, mock_hass, mock_entry, mock_account
    ):
        hourly = [HourlyUsage(date="2025-08-01", time="1:00", kwh=1.0)]
        daily = [DailyUsage(date="2025-08-02", kwh=29.8, returned_kwh=28.32)]
        api = _make_mock_api(
            accounts=[mock_account], is_ami=True, hourly=hourly, daily=daily
        )
        coord = _make_coordinator(mock_hass, mock_entry)
        with patch(
            "custom_components.pacific_power.coordinator.PacificPowerApi",
            return_value=api,
        ):
            await coord._async_update_data()

        api.async_get_daily_usage.assert_awaited()
        calls = _returned_calls()
        assert len(calls) == 1
        assert [s["state"] for s in calls[0][2]] == [28.32]
        # Labeled with the day it happened, like consumption
        assert calls[0][2][0]["start"].date() == datetime(2025, 8, 2).date()
        # Hourly consumption comes from the interval data, not the daily rows
        usage = [
            c[0][2]
            for c in mock_async_add_external_statistics.call_args_list
            if c[0][1]["statistic_id"].endswith("_energy_consumption")
        ]
        assert [s["state"] for s in usage[0]] == [1.0]


# ---- Several services on one account ----


def _service(agreement, site_idn):
    return AccountInfo("12345", "001", agreement, "123 Main St", site_idn=site_idn)


class TestMatchAccount:
    def test_matches_on_agreement(self, mock_hass, mock_entry):
        mock_entry.data = {**mock_entry.data, "agreement_sequence": "02"}
        coord = _make_coordinator(mock_hass, mock_entry)
        coord._match_account([_service("01", 100), _service("02", 200)])
        assert coord._account.site_idn == 200

    def test_only_service_used_when_renumbered(self, mock_hass, mock_entry):
        mock_hass.config_entries.async_entries.return_value = [mock_entry]
        coord = _make_coordinator(mock_hass, mock_entry)
        coord._match_account([_service("07", 700)])
        assert coord._account.site_idn == 700
        assert coord._account.agreement_sequence == "07"

    def test_no_fallback_onto_service_another_entry_tracks(
        self, mock_hass, mock_entry
    ):
        """If our service closed, never take over the one left."""
        other = MagicMock()
        other.entry_id = "other"
        other.data = {
            "customer_idn": "12345",
            "account_sequence": "001",
            "agreement_sequence": "07",
        }
        mock_hass.config_entries.async_entries.return_value = [mock_entry, other]
        coord = _make_coordinator(mock_hass, mock_entry)
        with pytest.raises(PacificPowerApiError):
            coord._match_account([_service("07", 700)])

    def test_ambiguous_without_match_fails(self, mock_hass, mock_entry):
        coord = _make_coordinator(mock_hass, mock_entry)
        with pytest.raises(PacificPowerApiError):
            coord._match_account([_service("07", 700), _service("08", 800)])

    def test_account_missing_keeps_stored_details(self, mock_hass, mock_entry):
        coord = _make_coordinator(mock_hass, mock_entry)
        coord._match_account([AccountInfo("99999", "001", "01", "x", site_idn=5)])
        assert coord._account.site_idn == 0


class TestServiceStatistics:
    @pytest.mark.asyncio
    async def test_stat_key_and_name_from_entry(self, mock_hass, mock_entry):
        mock_entry.data = {
            **mock_entry.data,
            CONF_STAT_KEY: "12345_001_02",
            CONF_SERVICE_LABEL: "service 02",
        }
        mock_entry.options = {CONF_COST_PER_KWH: 0.1}
        mock_statistics_during_period.return_value = {}
        mock_statistics_during_period.side_effect = None
        mock_async_add_external_statistics.reset_mock()

        coord = _make_coordinator(mock_hass, mock_entry)
        await coord._insert_statistics([(datetime(2025, 8, 1, tzinfo=UTC), 10.0)])

        calls = mock_async_add_external_statistics.call_args_list
        usage_meta, cost_meta = calls[0][0][1], calls[1][0][1]
        assert usage_meta["statistic_id"] == (
            "pacific_power:12345_001_02_energy_consumption"
        )
        assert usage_meta["name"] == "Pacific Power 123 Main St service 02"
        assert cost_meta["statistic_id"] == "pacific_power:12345_001_02_energy_cost"
        assert cost_meta["name"] == "Pacific Power 123 Main St service 02 Cost"


# ---- Price from an entity ----


class _State:
    def __init__(self, state, last_changed):
        self.state = state
        self.last_changed = last_changed


T0 = datetime(2025, 8, 1, 0, tzinfo=UTC)
HOUR = timedelta(hours=1)


class TestEntityPrice:
    def _setup(self, mock_hass, mock_entry, history, stored=None, current=None,
               rate=0.0):
        mock_entry.options = {
            CONF_COST_PER_KWH: rate,
            CONF_COST_ENTITY: "input_number.price",
        }
        mock_state_changes_during_period.reset_mock()
        mock_state_changes_during_period.return_value = {
            "input_number.price": history
        }

        cost_rows = [
            {"start": (T0 + i * HOUR).timestamp(), "state": v}
            for i, v in (stored or {}).items()
        ]

        def _stats(hass, start, end, ids, period, units, types):
            stat_id = next(iter(ids))
            if stat_id.endswith("energy_cost") and types == {"state"}:
                return {stat_id: cost_rows}
            return {}

        mock_statistics_during_period.side_effect = _stats
        mock_hass.states.get.return_value = (
            None if current is None else _State(current, T0)
        )
        mock_async_add_external_statistics.reset_mock()
        return _make_coordinator(mock_hass, mock_entry)

    def teardown_method(self):
        mock_statistics_during_period.side_effect = None
        mock_statistics_during_period.return_value = {}

    def _costs(self):
        calls = mock_async_add_external_statistics.call_args_list
        cost = [c for c in calls if c[0][1]["statistic_id"].endswith("energy_cost")]
        if not cost:
            return None
        return [(s["start"], round(s["state"], 6)) for s in cost[0][0][2]]

    @pytest.mark.asyncio
    async def test_each_hour_priced_at_its_own_time(self, mock_hass, mock_entry):
        # 0.10 from before the window, 0.30 from 01:00:02 (a timer that
        # fires a moment after the hour).
        history = [
            _State("0.10", T0 - timedelta(days=2)),
            _State("0.30", T0 + HOUR + timedelta(seconds=2)),
        ]
        coord = self._setup(mock_hass, mock_entry, history, current="0.99")
        await coord._insert_statistics([(T0, 10.0), (T0 + HOUR, 10.0)])

        assert self._costs() == [(T0, 1.0), (T0 + HOUR, 3.0)]
        args = mock_state_changes_during_period.call_args
        assert args.args[1] == T0
        assert args.args[2] > T0 + HOUR
        assert args.args[3] == "input_number.price"
        assert args.kwargs["include_start_time_state"] is True

    @pytest.mark.asyncio
    async def test_unavailable_is_not_carried_over(self, mock_hass, mock_entry):
        history = [
            _State("0.10", T0 - HOUR),
            _State("unavailable", T0 + timedelta(minutes=30)),
        ]
        coord = self._setup(mock_hass, mock_entry, history, rate=0.2)
        await coord._insert_statistics([(T0, 10.0), (T0 + HOUR, 10.0)])

        # Second hour has no recorded price: falls back to the fixed rate.
        assert self._costs() == [(T0, 1.0), (T0 + HOUR, 2.0)]

    @pytest.mark.asyncio
    async def test_stored_cost_kept_when_history_purged(self, mock_hass, mock_entry):
        coord = self._setup(
            mock_hass, mock_entry, [], stored={0: 1.23}, rate=0.2, current="0.5"
        )
        await coord._insert_statistics([(T0, 10.0), (T0 + HOUR, 10.0)])

        assert self._costs() == [(T0, 1.23), (T0 + HOUR, 2.0)]

    @pytest.mark.asyncio
    async def test_current_value_when_nothing_else(self, mock_hass, mock_entry):
        coord = self._setup(mock_hass, mock_entry, [], current="0.5")
        await coord._insert_statistics([(T0, 10.0)])

        assert self._costs() == [(T0, 5.0)]

    @pytest.mark.asyncio
    async def test_no_price_at_all_writes_no_cost(self, mock_hass, mock_entry):
        coord = self._setup(mock_hass, mock_entry, [], current="unknown")
        await coord._insert_statistics([(T0, 10.0)])

        assert self._costs() is None
        assert mock_async_add_external_statistics.call_count == 1

    @pytest.mark.asyncio
    async def test_bad_numbers_rejected(self, mock_hass, mock_entry):
        history = [_State("nan", T0 - HOUR), _State("-1", T0 + HOUR - HOUR / 2)]
        coord = self._setup(mock_hass, mock_entry, history, rate=0.2)
        await coord._insert_statistics([(T0, 10.0), (T0 + HOUR, 10.0)])

        assert self._costs() == [(T0, 2.0), (T0 + HOUR, 2.0)]

    @pytest.mark.asyncio
    async def test_zero_price_is_a_price(self, mock_hass, mock_entry):
        history = [_State("0", T0 - HOUR)]
        coord = self._setup(mock_hass, mock_entry, history, rate=0.2)
        await coord._insert_statistics([(T0, 10.0)])

        assert self._costs() == [(T0, 0.0)]
