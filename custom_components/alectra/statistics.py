"""Long-term statistics helper for Alectra Green Button data.

Injects historical hourly interval data into Home Assistant's external
statistics so it shows up in the Energy Dashboard with full hourly
resolution, going back as far as the data custodian provides (~40 days
of hourly intervals from Alectra).

External statistics are stored separately from entity state history and
are de-duplicated by (statistic_id, start), so it's safe to call this
every coordinator refresh — HA will just update/replace existing rows.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import logging

from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
)
from homeassistant.core import HomeAssistant

from .const import DOMAIN
from .model import INTERVAL_COST_SCALE, UOM_WH, IntervalReading, MeterReading, UsagePoint
from .redact import get_logger

_LOGGER = get_logger(__name__)


def _short_hash(text: str) -> str:
    """Short, stable hash of an ESPI resource URL.

    Statistic IDs already in users' recorders and Energy Dashboards were
    built with this formula, so it must not change.
    """
    return hashlib.sha1(text.encode()).hexdigest()[:10]


def _stat_id(kind: str, usage_point_id: str, meter_reading_id: str) -> str:
    """Build a stable external statistic_id.

    Format: ``alectra:meter_<up_hash>_<mr_hash>_<kind>``
    """
    up_hash = _short_hash(usage_point_id)
    mr_hash = _short_hash(meter_reading_id)
    return f"{DOMAIN}:meter_{up_hash}_{mr_hash}_{kind}"


async def async_insert_statistics(
    hass: HomeAssistant,
    usage_points: list[UsagePoint],
) -> None:
    """Insert all historical hourly interval data as external statistics.

    HA de-duplicates external statistics by (statistic_id, start), so it is
    safe to reinsert the same hours on every refresh without clearing first.
    """
    for up in usage_points:
        for mr in up.meter_readings:
            rt = mr.reading_type
            if not rt:
                continue
            if rt.interval_length != 3600:
                continue
            try:
                _insert_meter_stats(hass, up, mr)
            except Exception:  # noqa: BLE001
                # Don't let one meter reading block the others.
                _LOGGER.exception("Failed to insert statistics for a meter reading")


def _insert_meter_stats(
    hass: HomeAssistant,
    up: UsagePoint,
    mr: MeterReading,
) -> None:
    """Insert statistics for a single hourly MeterReading."""
    rt = mr.reading_type
    if not rt:
        return

    # Dedupe readings by start timestamp — the CMD batch response contains
    # many duplicate IntervalBlocks with overlapping time ranges. Only
    # include per-reading duration == 3600 (1 hour) to exclude daily
    # cumulative odometer rows mixed in with hourly data.
    by_start: dict[int, IntervalReading] = {}
    total_seen = 0
    for block in mr.interval_blocks:
        for reading in block.readings:
            total_seen += 1
            if reading.duration != 3600:
                continue
            by_start[reading.start] = reading
    all_readings = [by_start[k] for k in sorted(by_start)]

    _LOGGER.info(
        "MeterReading %s: %d raw readings -> %d unique hourly readings",
        _short_hash(mr.id),
        total_seen,
        len(all_readings),
    )

    if not all_readings:
        return

    # --- Energy statistics ---
    energy_stat_id = _stat_id("energy", up.id, mr.id)
    energy_meta: StatisticMetaData = {
        "source": DOMAIN,
        "statistic_id": energy_stat_id,
        "name": f"Alectra {up.title or 'Meter'} Hourly Energy".strip(),
        "unit_of_measurement": "kWh",
        "unit_class": "energy",
        "mean_type": StatisticMeanType.NONE,
        "has_mean": False,
        "has_sum": True,
    }
    energy_data: list[StatisticData] = []
    energy_running_sum = 0.0
    cost_data: list[StatisticData] = []
    cost_running_sum = 0.0
    has_cost = False

    for reading in all_readings:
        energy_raw = reading.value * rt.multiplier
        if rt.uom == UOM_WH:
            kwh = energy_raw / 1000.0
        else:
            kwh = energy_raw
        energy_running_sum += kwh

        start_dt = datetime.fromtimestamp(reading.start, tz=timezone.utc)
        start_dt = start_dt.replace(minute=0, second=0, microsecond=0)

        energy_data.append(
            StatisticData(
                start=start_dt,
                state=round(kwh, 4),
                sum=round(energy_running_sum, 4),
            )
        )

        if reading.cost is not None:
            has_cost = True
            cost_dollars = reading.cost * INTERVAL_COST_SCALE
            cost_running_sum += cost_dollars
            cost_data.append(
                StatisticData(
                    start=start_dt,
                    state=round(cost_dollars, 5),
                    sum=round(cost_running_sum, 5),
                )
            )

    _LOGGER.info(
        "Inserting %d hourly energy statistics for %s (total %.2f kWh)",
        len(energy_data),
        energy_stat_id,
        energy_running_sum,
    )
    async_add_external_statistics(hass, energy_meta, energy_data)

    if has_cost and cost_data:
        cost_stat_id = _stat_id("cost", up.id, mr.id)
        cost_meta: StatisticMetaData = {
            "source": DOMAIN,
            "statistic_id": cost_stat_id,
            "name": f"Alectra {up.title or 'Meter'} Hourly Cost".strip(),
            "unit_of_measurement": "CAD",
            # Currency has no recorder unit converter, so no unit_class.
            "unit_class": None,
            "mean_type": StatisticMeanType.NONE,
            "has_mean": False,
            "has_sum": True,
        }
        _LOGGER.info(
            "Inserting %d hourly cost statistics for %s (total $%.2f)",
            len(cost_data),
            cost_stat_id,
            cost_running_sum,
        )
        async_add_external_statistics(hass, cost_meta, cost_data)
