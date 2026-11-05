"""Pure Standard SSD tier mapping and hourly transaction-cap calculations."""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from typing import Iterable, Literal

from pricing_updates.shared.cli import BUSINESS_ENTITY_METHODS

EFFECTIVE_DATE = date(2026, 12, 3)
LOOKBACK_DAYS = 30
READ_METRIC = "Composite Disk Read Operations/sec"
WRITE_METRIC = "Composite Disk Write Operations/sec"
METRIC_NAMES = (READ_METRIC, WRITE_METRIC)
TRANSACTION_SIZE_KIB = 256

Status = Literal["Complete", "Partial", "Failed"]
STATUSES: tuple[Status, ...] = ("Complete", "Partial", "Failed")
SUCCESS_STATUSES = ("Complete",)


def transactions_per_io(estimated_io_size_kib: float | None = None) -> int:
    if estimated_io_size_kib is None:
        return 1
    if (
        isinstance(estimated_io_size_kib, bool)
        or not isinstance(estimated_io_size_kib, (int, float))
        or not math.isfinite(estimated_io_size_kib) or estimated_io_size_kib <= 0
    ):
        raise ValueError("Estimated I/O size must be a finite number greater than zero (KiB)")
    return max(1, math.ceil(estimated_io_size_kib / TRANSACTION_SIZE_KIB))


@dataclass(frozen=True)
class DiskTier:
    name: str
    max_gib: int
    old_lrs: int
    new_lrs: int
    old_zrs: int
    new_zrs: int

    def caps(self, redundancy: str) -> tuple[int, int]:
        if redundancy == "LRS":
            return self.old_lrs, self.new_lrs
        if redundancy == "ZRS":
            return self.old_zrs, self.new_zrs
        raise ValueError(f"Unsupported redundancy: {redundancy!r}")


# Old caps: Standard SSD billing caps; new caps: advisory effective 2026-12-03.
TIERS = (
    DiskTier("E1", 4, 6800, 13600, 7800, 15600),
    DiskTier("E2", 8, 13400, 26800, 15400, 30800),
    DiskTier("E3", 16, 26600, 53200, 30600, 61200),
    DiskTier("E4", 32, 43400, 86800, 61000, 122000),
    DiskTier("E6", 64, 81200, 162400, 114400, 228800),
    DiskTier("E10", 128, 147200, 294400, 214000, 428000),
    DiskTier("E15", 256, 274000, 548000, 398400, 796800),
    DiskTier("E20", 512, 502000, 1004000, 737600, 1475200),
    DiskTier("E30", 1024, 829200, 1658400, 1238800, 2477600),
    DiskTier("E40", 2048, 893000, 1786000, 1344700, 2689400),
    DiskTier("E50", 4096, 1578400, 3156800, 2405600, 4811200),
    DiskTier("E60", 8192, 2777500, 5555000, 4243900, 8487800),
    DiskTier("E70", 16384, 4379300, 8758600, 7353100, 14706200),
    DiskTier("E80", 32767, 9478400, 18956800, 14706200, 29412400),
)


def get_tier(capacity_gib: object) -> DiskTier:
    if (
        isinstance(capacity_gib, bool)
        or not isinstance(capacity_gib, (int, float))
        or not math.isfinite(capacity_gib)
        or capacity_gib <= 0
        or capacity_gib != int(capacity_gib)
    ):
        raise ValueError(f"Invalid disk capacity in GiB: {capacity_gib!r}")
    for tier in TIERS:
        if capacity_gib <= tier.max_gib:
            return tier
    raise ValueError(f"No Standard SSD tier for {capacity_gib} GiB")


def get_redundancy(sku: str) -> str:
    supported = {"standardssd_lrs": "LRS", "standardssd_zrs": "ZRS"}
    if sku.lower() not in supported:
        raise ValueError(f"Unsupported Standard SSD SKU: {sku!r}")
    return supported[sku.lower()]


def utc_hour(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Timestamp must include a UTC offset")
    value = value.astimezone(timezone.utc)
    if value.minute or value.second or value.microsecond:
        raise ValueError("Timestamp must be aligned to a complete UTC hour")
    return value


@dataclass(frozen=True)
class TimeWindow:
    start: datetime
    end: datetime

    def __post_init__(self) -> None:
        start, end = utc_hour(self.start), utc_hour(self.end)
        if end <= start:
            raise ValueError("Window start must be before window end")
        object.__setattr__(self, "start", start)
        object.__setattr__(self, "end", end)

    @property
    def expected_hours(self) -> int:
        return (self.end - self.start) // timedelta(hours=1)


@dataclass(frozen=True)
class UsageDay:
    day: date
    tier: DiskTier | None
    redundancy: str | None
    operations: float = 0
    gate_eligible: bool = True
    warning: str = ""
    has_negative_adjustments: bool = False
    capacity_configurations: tuple[tuple[str, str], ...] = ()
    has_other_disk_type: bool = False


@dataclass(frozen=True)
class Disk:
    resource_id: str
    name: str
    subscription_id: str
    subscription_name: str
    resource_group: str
    location: str
    sku: str
    capacity_gib: object
    state: str = ""
    managed_by: str = ""
    created_at: str = ""
    tenant_id: str = ""
    warning: str = ""
    last_ownership_update_time: str = ""
    history: tuple[UsageDay, ...] = ()
    inventory_source: str = "Live inventory"
    host_caching: str = "Unknown"
    disk_role: str = "Unknown"


def disk_configurations(disk: Disk) -> tuple[tuple[DiskTier, str], ...]:
    if disk.history:
        return tuple(dict.fromkeys(
            (day.tier, day.redundancy) for day in disk.history
            if day.tier is not None and day.redundancy is not None and not day.warning
        ))
    return ((get_tier(disk.capacity_gib), get_redundancy(disk.sku)),)


def assessment_configuration(disk: Disk) -> tuple[DiskTier | None, str | None]:
    configurations = disk_configurations(disk)
    tiers = {tier for tier, _ in configurations}
    redundancies = {redundancy for _, redundancy in configurations}
    return (
        next(iter(tiers)) if len(tiers) == 1 else None,
        next(iter(redundancies)) if len(redundancies) == 1 else None,
    )


def expected_disk_hours(disk: Disk, window: TimeWindow) -> int:
    if not disk.history:
        return window.expected_hours
    days = {day.day for day in disk.history}
    return sum(
        (window.start + timedelta(hours=hour)).date() in days
        for hour in range(window.expected_hours)
    )


@dataclass(frozen=True)
class BillingComponent:
    redundancy: str
    before: float
    after: float


@dataclass(frozen=True)
class HourlyActivity:
    timestamp: datetime
    read_average: float | None
    write_average: float | None


@dataclass(frozen=True)
class Assessment:
    disk: Disk
    status: Status
    tier: DiskTier | None = None
    redundancy: str | None = None
    observed_hours: int | None = None
    transactions: float | None = None
    billable_before: float | None = None
    billable_after: float | None = None
    additional: float | None = None
    increase_fraction: float | None = None
    hours_above_old_cap: int | None = None
    hours_above_new_cap: int | None = None
    metrics_queried: bool = True
    warning: str = ""
    meter_id: str | None = None
    estimated_cost_before: float | None = None
    estimated_cost_after: float | None = None
    cost_difference: float | None = None
    quantity_source: str = "Monitor"
    expected_hours: int | None = None
    components: tuple[BillingComponent, ...] = ()
    io_operations: float | None = None


def failed_assessment(disk: Disk, message: str) -> Assessment:
    tier, redundancy = assessment_configuration(disk)
    return Assessment(disk, "Failed", tier, redundancy, warning=message)


def usage_assessment(disk: Disk, window: TimeWindow) -> Assessment | None:
    if not disk.history:
        return None
    if window.start.hour or window.end.hour:
        raise ValueError("Usage-based quantities require UTC-midnight window bounds")
    history = tuple(
        day for day in disk.history if window.start.date() <= day.day < window.end.date()
    )
    if not history:
        return None
    if history != disk.history:
        disk = replace(disk, history=history)
    for day in disk.history:
        if (
            day.tier is None or day.redundancy is None or day.warning
            or not day.gate_eligible or day.has_negative_adjustments
            or not math.isfinite(day.operations) or day.operations < 0
        ):
            return None
        cap = day.tier.caps(day.redundancy)[0]
        if cap - day.operations <= max(1e-6, cap * 1e-10):
            return None
    total = math.fsum(day.operations for day in disk.history)
    tier, redundancy = assessment_configuration(disk)
    components = tuple(
        BillingComponent(
            red,
            math.fsum(day.operations for day in disk.history if day.redundancy == red),
            math.fsum(day.operations for day in disk.history if day.redundancy == red),
        )
        for red in sorted({day.redundancy for day in disk.history if day.redundancy is not None})
    )
    return Assessment(
        disk, "Complete", tier, redundancy, transactions=total,
        billable_before=total, billable_after=total, additional=0,
        increase_fraction=0 if total else None,
        metrics_queried=False, quantity_source="Usage details",
        expected_hours=expected_disk_hours(disk, window), components=components,
        warning="Monitor skipped: every Standard SSD billing day's transaction quantity "
        "is strictly below its old hourly cap. Missing transaction rows are treated as zero. "
        "Quantities are billed transaction units, not observed I/O operations.",
    )


def inactive_assessment(disk: Disk, window: TimeWindow) -> Assessment | None:
    if disk.history:
        return None
    if disk.state.lower() not in ("unattached", "reserved", "activesas"):
        return None
    timestamp = disk.last_ownership_update_time.strip()
    if timestamp:
        try:
            changed = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"Invalid LastOwnershipUpdateTime: {timestamp!r}") from exc
        if changed.tzinfo is None or changed.utcoffset() is None:
            raise ValueError("LastOwnershipUpdateTime must include a UTC offset")
        if changed.astimezone(timezone.utc) > window.start:
            return None
        reason = "The ownership change was at or before the observation window."
    else:
        reason = (
            "Empty LastOwnershipUpdateTime is assumed to mean the current state "
            "has persisted throughout the observation window."
        )
    return Assessment(
        disk=disk, status="Complete", tier=get_tier(disk.capacity_gib),
        redundancy=get_redundancy(disk.sku), observed_hours=0, transactions=0,
        billable_before=0, billable_after=0, additional=0,
        hours_above_old_cap=0, hours_above_new_cap=0,
        metrics_queried=False, quantity_source="Assumed zero", io_operations=0,
        warning=f"Metrics skipped: disk is {disk.state}. {reason} Zero activity inferred.",
    )


def estimate_impact(
    disk: Disk,
    window: TimeWindow,
    activity: Iterable[HourlyActivity],
    *, estimated_io_size_kib: float | None = None,
) -> Assessment:
    multiplier = transactions_per_io(estimated_io_size_kib)
    tier, redundancy = assessment_configuration(disk)
    history = {day.day: day for day in disk.history}
    expected = expected_disk_hours(disk, window)
    seen: set[datetime] = set()
    operations: list[float] = []
    capped: list[tuple[str, float, float, float, float, float]] = []
    has_values = False
    for hour in activity:
        timestamp = utc_hour(hour.timestamp)
        if not window.start <= timestamp < window.end:
            raise ValueError(f"Metric timestamp outside requested window: {timestamp}")
        if timestamp in seen:
            raise ValueError(f"Duplicate metric timestamp: {timestamp}")
        seen.add(timestamp)
        if history:
            day = history.get(timestamp.date())
            if day is None or day.tier is None or day.redundancy is None or day.warning:
                continue
            old_cap, new_cap = day.tier.caps(day.redundancy)
            hour_redundancy = day.redundancy
        else:
            if tier is None or redundancy is None:
                raise ValueError("Disk has no applicable transaction caps")
            old_cap, new_cap = tier.caps(redundancy)
            hour_redundancy = redundancy
        for value in (hour.read_average, hour.write_average):
            if value is not None and (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or value < 0
            ):
                raise ValueError(f"Invalid operations/sec value: {value!r}")
            if value is not None:
                has_values = True
        if hour.read_average is not None and hour.write_average is not None:
            io_count = (hour.read_average + hour.write_average) * 3600.0
            if not math.isfinite(io_count):
                raise ValueError("Hourly operations overflowed")
            count = io_count * multiplier
            if not math.isfinite(count):
                raise ValueError("Hourly estimated transactions overflowed")
            operations.append(io_count)
            capped.append((
                hour_redundancy, count, min(count, old_cap), min(count, new_cap), old_cap, new_cap,
            ))

    observed = len(operations)
    if not observed:
        if has_values or disk.history:
            return Assessment(
                disk, "Partial" if has_values else "Failed", tier, redundancy, observed_hours=0,
                expected_hours=expected,
                warning="No usable paired metrics with known historical caps."
                if disk.history else "Read/write metric values are unpaired; no hourly totals "
                "can be calculated. No extrapolation.",
            )
        return Assessment(
            disk, "Complete", tier, redundancy, observed_hours=0,
            transactions=0, billable_before=0, billable_after=0, additional=0,
            hours_above_old_cap=0, hours_above_new_cap=0,
            quantity_source="Assumed zero",
            io_operations=0,
            warning="No read/write metric values returned; zero activity assumed.",
        )
    before = math.fsum(item[2] for item in capped)
    after = math.fsum(item[3] for item in capped)
    status: Status = "Complete" if observed == expected else "Partial"
    warning = ""
    if status == "Partial":
        warning = (
            f"Observed-hour subtotals only: {observed}/{expected} hours. "
            "No extrapolation to the full assessment window."
        )
    elif before == 0:
        warning = "Percentage increase is undefined because the before total is zero."
    return Assessment(
        disk=disk, status=status, tier=tier, redundancy=redundancy,
        observed_hours=observed, transactions=math.fsum(item[1] for item in capped),
        io_operations=math.fsum(operations),
        billable_before=before, billable_after=after, additional=after - before,
        increase_fraction=(after - before) / before if before else None,
        hours_above_old_cap=sum(item[1] > item[4] for item in capped),
        hours_above_new_cap=sum(item[1] > item[5] for item in capped),
        warning=warning, expected_hours=expected if disk.history else None,
        components=tuple(
            BillingComponent(
                red, math.fsum(item[2] for item in capped if item[0] == red),
                math.fsum(item[3] for item in capped if item[0] == red),
            )
            for red in sorted({item[0] for item in capped})
        ) if disk.history else (),
    )
