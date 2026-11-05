"""Core-backed unit adapters, customer price schedules and conservative spill."""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

from core.units_of_measure import get_quantity, get_unit_price
from pricing_updates.storage_reservations.catalog import Family, billing_unit, supported_billing_unit


@dataclass(frozen=True)
class Band:
    minimum: float
    before: float
    after: float


@dataclass(frozen=True)
class Stream:
    meter_id: str
    resource_id: str
    demand: np.ndarray
    bands: tuple[Band, ...]
    day_factor: float

    def __post_init__(self) -> None:
        if not self.bands or self.bands[0].minimum != 0:
            raise ValueError("A price schedule must start at zero.")
        if not np.isfinite(self.demand).all() or (self.demand < 0).any():
            raise ValueError("Daily capacity must be finite and nonnegative.")
        for index, band in enumerate(self.bands):
            if not all(math.isfinite(value) and value >= 0 for value in (band.minimum, band.before, band.after)):
                raise ValueError("Invalid price band.")
            if index:
                previous = self.bands[index - 1]
                if band.minimum <= previous.minimum:
                    raise ValueError("Tier minimums must strictly increase.")
                if band.before > previous.before or band.after > previous.after:
                    raise ValueError("Increasing marginal price schedules require allocation review.")

    def segments(self, day: int, after: bool) -> list[tuple[float, float]]:
        quantity = float(self.demand[day])
        result = []
        for index, band in enumerate(self.bands):
            upper = self.bands[index + 1].minimum if index + 1 < len(self.bands) else quantity
            width = max(0.0, min(quantity, upper) - band.minimum)
            if width:
                result.append(((band.after if after else band.before) * self.day_factor, width))
        return result


def unit_adapter(family: Family, unit: str, days: int) -> tuple[str, str, float, float]:
    """Return canonical source/target, quantity-to-capacity and daily cost factors."""
    unit = billing_unit(unit)
    if not supported_billing_unit(family, unit):
        raise ValueError(f"Unsupported {family} billing unit: {unit}")
    if family == "ANF":
        return unit, "1 GiB/Hour", 1 / 24, 24
    if family == "Premium SSD":
        return unit, "1/Month", 730 / 24, 24 / 730
    # Storage billing GB labels denote binary capacity, unlike generic SI GB.
    canonical = unit.replace("GB", "GiB").replace("TB", "TiB").replace("PB", "PiB")
    return canonical, "1 GiB/Month", float(days), 1 / days


def capacity_quantity(family: Family, unit: str, quantity: float, days: int) -> float:
    source, target, factor, _ = unit_adapter(family, unit, days)
    return get_quantity(source, quantity, target) * factor


def normalize_rate(family: Family, unit: str, price: float, days: int) -> tuple[float, float]:
    source, target, _, factor = unit_adapter(family, unit, days)
    return get_unit_price(source, price, target), factor


@dataclass(frozen=True)
class Replay:
    baseline_before: float
    baseline_after: float
    spill_before: float
    spill_after: float
    average_demand: float
    average_covered: float
    average_unused: float


class DailyReplay:
    """Conservative residual allocation within the supplied price assumptions."""

    def __init__(self, streams: tuple[Stream, ...]) -> None:
        if not streams:
            raise ValueError("A pool requires demand streams.")
        self.days = len(streams[0].demand)
        if not self.days or any(len(stream.demand) != self.days for stream in streams):
            raise ValueError("Demand streams must share the complete reference month.")
        self.demand = np.sum([stream.demand for stream in streams], axis=0)
        self.segments = {
            after: [
                sorted(
                    [segment for stream in streams for segment in stream.segments(day, after)],
                    key=lambda segment: segment[0], reverse=True,
                )
                for day in range(self.days)
            ]
            for after in (False, True)
        }
        self.baseline = {
            after: math.fsum(rate * width for day in self.segments[after] for rate, width in day)
            for after in (False, True)
        }

    def evaluate(self, capacity: float) -> Replay:
        spill = {}
        for after in (False, True):
            costs = []
            for demand, segments in zip(self.demand, self.segments[after], strict=True):
                remaining = max(0.0, float(demand) - capacity)
                for rate, width in segments:
                    take = min(remaining, width)
                    costs.append(take * rate)
                    remaining -= take
                    if remaining <= 1e-9:
                        break
            spill[after] = math.fsum(costs)
        return Replay(
            self.baseline[False], self.baseline[True], spill[False], spill[True],
            float(np.mean(self.demand)),
            float(np.mean(np.minimum(self.demand, capacity))),
            float(np.mean(np.maximum(capacity - self.demand, 0))),
        )
