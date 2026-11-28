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
from .model import UOM_WH, IntervalReading, MeterReading, UsagePoint

_LOGGER = logging.getLogger(__name__)


def _stable_id(url: str) -> str:
    """Extract a short stable identifier from an ESPI resource URL.

    Uses the last path segment (the resource's own identifier) rather than
    hashing the full URL, so the ID persists across URL structure changes.
    """
    parts = url.rstrip("/").split("/")
    for part in reversed(parts):
        if part:
            return part.replace("-", "")[:10]
    return hashlib.sha1(url.encode()).hexdigest()[:10]


def _stat_id(kind: str, usage_point_id: str, meter_reading_id: str) -> str:
    """Build a stable external statistic_id.

    Format: ``alectra:meter_<up_seg>_<mr_seg>_<kind>``
    """
    up_seg = _stable_id(usage_point_id)
    mr_seg = _stable_id(meter_reading_id)
    return f"{DOMAIN}:meter_{up_seg}_{mr_seg}_{kind}"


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
            _insert_meter_stats(hass, up, mr)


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
        mr.id,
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
            # Alectra publishes a per-kWh RATE in the ESPI cost field
            # (e.g., 9800 = $0.098/kWh off-peak), not the total interval cost.
            rate_per_kwh = reading.cost / 100000.0
            cost_dollars = rate_per_kwh * kwh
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
        # Currency statistics have no unit converter in HA, so unit_class
        # is omitted entirely. Newer recorder versions silently drop the
        # entire batch if unit_class is set to None or to a string that
        # doesn't map to a registered converter.
        cost_meta: StatisticMetaData = {
            "source": DOMAIN,
            "statistic_id": cost_stat_id,
            "name": f"Alectra {up.title or 'Meter'} Hourly Cost".strip(),
            "unit_of_measurement": "CAD",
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
