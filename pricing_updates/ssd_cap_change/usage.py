"""Historical disk inventory and daily transaction quantities from usage exports."""

from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from typing import Iterable

import pandas as pd

from core._sources_common import ColumnFilter
from core.region_translation.uniformize import to_arm_location_value
from core.units_of_measure import get_quantity
from core.usage_data import UsageMetadata, load_usage_details
from pricing_updates.ssd_cap_change.impact import Disk, TIERS, TimeWindow, UsageDay


logger = logging.getLogger(__name__)
STANDARD_SSD = "standard ssd managed disks"
CAPACITY = re.compile(r"^(E\d+) (LRS|ZRS) Disks?$", re.IGNORECASE)
TRANSACTIONS = re.compile(r"^E\d+ (LRS|ZRS) Disk Operations$", re.IGNORECASE)
DISK_ID = re.compile(
    r"^/subscriptions/([^/]+)/resourceGroups/([^/]+)/providers/Microsoft\.Compute/disks/([^/]+)$",
    re.IGNORECASE,
)
MANAGED_DEVOPS_POOL_ID = re.compile(
    r"/subscriptions/[^/]+/resourceGroups/[^/]+/providers/"
    r"Microsoft\.DevOpsInfrastructure/pools/[^/]+",
    re.IGNORECASE,
)


@dataclass
class _DailyUsage:
    capacity_meters: set[str] = field(default_factory=set)
    operations: list[float] = field(default_factory=list)
    transaction_redundancies: set[str] = field(default_factory=set)
    has_negative: bool = False


def load_usage_source(
    path: str, subscription_ids: list[str] | None = None,
    *, cache_dir: str | None = None,
) -> tuple[pd.DataFrame, UsageMetadata]:
    filters = {"MeterCategory": ColumnFilter(("Storage",), op="in")}
    if subscription_ids:
        filters["SubscriptionId"] = ColumnFilter(subscription_ids, op="iin")
    return load_usage_details(
        path=path,
        columns=[
            "ResourceId", "ResourceLocation", "SubscriptionName", "Date",
            "MeterName", "MeterSubCategory", "Quantity", "UnitOfMeasure",
        ],
        filters=filters, return_metadata=True, cache_path_directory=cache_dir,
    )


def observed_usage_bounds(metadata: UsageMetadata) -> tuple[date, date]:
    first = pd.to_datetime(metadata.usage_start_date, utc=True)
    last = pd.to_datetime(metadata.usage_end_date, utc=True)
    if pd.isna(first) or pd.isna(last) or first > last:
        raise ValueError("Usage details do not provide a valid observed usage date range")
    return first.date(), last.date()


def _history_warnings(history: Iterable[UsageDay]) -> str:
    warnings = []
    negative_days = 0
    for day in history:
        if day.warning:
            warnings.append(day.warning)
        negative_days += day.has_negative_adjustments
    if negative_days:
        warnings.append(
            "Usage-based skipping disabled: negative transaction adjustments on "
            f"{negative_days} billing {'day' if negative_days == 1 else 'days'}; using Monitor."
        )
    return " ".join(dict.fromkeys(warnings))


def load_usage_inventory(
    path: str, window: TimeWindow, subscription_ids: list[str] | None = None,
    *, source: tuple[pd.DataFrame, UsageMetadata] | None = None,
    cache_dir: str | None = None,
) -> list[Disk]:
    frame, metadata = source if source is not None else load_usage_source(
        path, subscription_ids, cache_dir=cache_dir,
    )
    first_day, last_day = observed_usage_bounds(metadata)
    requested_last = (window.end - timedelta(microseconds=1)).date()
    if not first_day <= window.start.date() <= requested_last <= last_day:
        raise ValueError(
            f"Requested dates must be within observed usage dates {first_day} through {last_day}"
        )
    dates = pd.to_datetime(frame["Date"], utc=True, errors="raise")
    if dates.isna().any():
        raise ValueError("Usage details contain missing dates")
    frame = frame.loc[
        dates.ge(pd.Timestamp(window.start).normalize()) & dates.lt(pd.Timestamp(window.end))
    ].copy()
    frame["Day"] = dates.loc[frame.index].dt.date
    frame["Key"] = frame["ResourceId"].astype("string").str.strip().str.lower()
    valid_ids = frame["Key"].str.match(DISK_ID, na=False)
    identifiable_meter = frame["MeterName"].astype("string").str.match(CAPACITY, na=False) | frame[
        "MeterName"
    ].astype("string").str.match(TRANSACTIONS, na=False)
    standard_usage = (
        frame["MeterSubCategory"].astype("string").str.lower().eq(STANDARD_SSD)
        & identifiable_meter
    )
    pool_ids = frame["Key"].str.fullmatch(MANAGED_DEVOPS_POOL_ID, na=False)
    excluded_pool_rows = int((standard_usage & pool_ids).sum())
    if excluded_pool_rows:
        logger.warning(
            "Excluded %d Standard SSD usage rows attributed to Managed DevOps Pools; "
            "pool charges are not included in the per-disk assessment or Premium recommendations.",
            excluded_pool_rows,
        )
    if (standard_usage & ~valid_ids & ~pool_ids).any():
        raise ValueError("Standard SSD usage contains missing or invalid disk resource IDs")
    frame = frame.loc[valid_ids].copy()
    standard = frame["MeterSubCategory"].astype("string").str.lower().eq(STANDARD_SSD)
    frame["Capacity"] = frame["MeterName"].astype("string").str.match(CAPACITY, na=False)
    frame["Transactions"] = frame["MeterName"].astype("string").str.match(TRANSACTIONS, na=False)
    unexpected = standard & ~frame["Capacity"] & ~frame["Transactions"] & ~frame[
        "MeterName"
    ].astype("string").str.contains("snapshot", case=False, na=False)
    if unexpected.any():
        raise ValueError(
            "Unrecognized Standard SSD usage meters: "
            + ", ".join(sorted(frame.loc[unexpected, "MeterName"].astype(str).unique()))
        )
    frame["Standard"] = standard.fillna(False)
    frame["OtherDiskType"] = (
        ~standard
        & frame["MeterSubCategory"].astype("string").str.contains(
            "managed disks|ultra disks", case=False, na=False,
        ).fillna(False)
        & ~frame["MeterName"].astype("string").str.contains("snapshot", case=False, na=False)
    )
    keys = set(frame.loc[standard & (frame["Capacity"] | frame["Transactions"]), "Key"])
    frame = frame.loc[frame["Key"].isin(keys)]
    tiers = {tier.name: tier for tier in TIERS}
    unit_factors: dict[str, float] = {}
    disks = []
    for key, group in frame.groupby("Key", observed=True, sort=True):
        source_id = str(group["ResourceId"].iloc[0]).strip()
        identifier = DISK_ID.fullmatch(source_id)
        if identifier is None:
            raise ValueError(f"Invalid managed disk resource ID: {key}")
        historical = group.loc[group["Standard"] & (group["Capacity"] | group["Transactions"])]
        regions = {
            str(value).strip().lower() for value in historical["ResourceLocation"].dropna()
            if str(value).strip()
        }
        if len(regions) != 1:
            raise ValueError(f"Usage disk {source_id} has missing or conflicting regions: {regions}")
        region = next(iter(regions))
        if not region.isalnum():
            resolved = to_arm_location_value(region)
            if resolved is None:
                raise ValueError(f"Cannot resolve usage disk region: {source_id}: {region}")
            region = resolved
        history = []
        daily: dict[date, _DailyUsage] = {}
        other_days = set(group.loc[group["OtherDiskType"], "Day"])
        for record in historical.itertuples(index=False):
            entry = daily.setdefault(record.Day, _DailyUsage())
            if record.Capacity:
                entry.capacity_meters.add(str(record.MeterName).upper())
            if not record.Transactions:
                continue
            if pd.isna(record.Quantity) or isinstance(record.Quantity, bool):
                raise ValueError(f"Missing/invalid transaction quantity for {source_id} on {record.Day}")
            amount = float(record.Quantity)
            if not math.isfinite(amount):
                raise ValueError(f"Non-finite transaction quantity for {source_id} on {record.Day}")
            unit = str(record.UnitOfMeasure)
            if unit not in unit_factors:
                factor = get_quantity(unit, 1, "1")
                if not math.isfinite(factor) or factor <= 0:
                    raise ValueError(f"Invalid transaction unit for {source_id}: {unit!r}")
                unit_factors[unit] = factor
            count = amount * unit_factors[unit]
            if not math.isfinite(count):
                raise ValueError(f"Normalized transaction quantity overflowed for {source_id}")
            entry.operations.append(count)
            entry.has_negative |= amount < 0
            transaction_meter = TRANSACTIONS.fullmatch(str(record.MeterName))
            if transaction_meter is not None:
                entry.transaction_redundancies.add(transaction_meter.group(1).upper())
        for day, entry in sorted(daily.items()):
            capacity = entry.capacity_meters
            tier = None
            redundancy = None
            problem = ""
            configurations = []
            for meter in capacity:
                matched = CAPACITY.fullmatch(meter)
                if matched is not None:
                    candidate = tiers.get(matched.group(1).upper())
                    if candidate is not None:
                        configurations.append((candidate, matched.group(2).upper()))
            if configurations and len(configurations) == len(capacity):
                tier, redundancy = max(
                    configurations, key=lambda configuration: configuration[0].caps(configuration[1]),
                )
            if redundancy is None:
                capacity_redundancies = {
                    matched.group(2).upper() for meter in capacity
                    if (matched := CAPACITY.fullmatch(meter)) is not None
                }
                known_redundancies = capacity_redundancies or entry.transaction_redundancies
                if len(known_redundancies) == 1:
                    redundancy = next(iter(known_redundancies))
            if tier is None or redundancy is None:
                problem = f"{day}: missing, unsupported, or ambiguous Standard SSD capacity tier."
            gate_eligible = (
                not entry.has_negative and not problem
                and len(set(configurations)) == 1 and day not in other_days
            )
            history.append(UsageDay(
                day, tier, redundancy, math.fsum(entry.operations), gate_eligible, problem,
                has_negative_adjustments=entry.has_negative,
                capacity_configurations=tuple(sorted({
                    (configuration.name, red) for configuration, red in configurations
                })),
                has_other_disk_type=day in other_days,
            ))
        names = historical["SubscriptionName"].dropna()
        reported_red = next((day.redundancy for day in history if day.redundancy), None)
        if reported_red is None:
            raise ValueError(f"Cannot determine historical disk redundancy for {source_id}")
        warning = (
            "Historical inventory from usage details; not proof of deletion. Actual size, "
            "attachment, creation and deletion timestamps are unknown."
        )
        historical_warnings = _history_warnings(history)
        if historical_warnings:
            warning += " " + historical_warnings
            logger.warning("%s: %s", source_id, historical_warnings)
        disks.append(Disk(
            resource_id=source_id, name=identifier.group(3),
            subscription_id=identifier.group(1),
            subscription_name=str(names.iloc[0]) if not names.empty else "",
            resource_group=identifier.group(2), location=region,
            sku=f"StandardSSD_{reported_red}", capacity_gib=None, state="Usage-only",
            warning=warning, history=tuple(history),
            inventory_source="Usage details",
        ))
    logger.info("Recovered %d historical Standard SSD disks from usage details", len(disks))
    return disks


def merge_usage_inventory(
    live_disks: Iterable[Disk], usage_disks: Iterable[Disk],
) -> list[Disk]:
    live_by_id = {disk.resource_id.lower(): disk for disk in live_disks}
    merged = {}
    for disk in usage_disks:
        key = disk.resource_id.lower()
        live = live_by_id.get(key)
        if live is not None:
            if live.location.strip().lower() != disk.location:
                raise ValueError(f"Live and usage regions disagree for {disk.resource_id}")
            historical_warnings = _history_warnings(disk.history)
            configurations = {
                (day.tier, day.redundancy) for day in disk.history
                if day.tier is not None and day.redundancy is not None
            }
            if len(configurations) > 1:
                historical_warnings += " Historical tiers/redundancies vary; caps apply per day."
            merged[key] = replace(
                live, history=disk.history,
                inventory_source="Live inventory + usage details",
                warning=" ".join(message for message in (
                    live.warning, "Historical caps from usage details.", historical_warnings,
                ) if message),
            )
        else:
            merged[key] = disk
    return sorted(merged.values(), key=lambda disk: disk.resource_id.lower())
