"""Inventory, assessment orchestration, and optional entity enrichment."""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from typing import Iterable, Mapping

import pandas as pd
import requests
from azure.core.credentials import TokenCredential
from azure.core.exceptions import AzureError
from rich.console import Console

from core.azure_resource_graph import run_graph_query
from core.pricesheet import PricesheetMetadata
from core.business_entity import (
    add_business_entity_column,
    get_business_entity_mapping,
)
from pricing_updates.ssd_cap_change import metrics, recommendations, retail, skus
from pricing_updates.ssd_cap_change.impact import (
    BUSINESS_ENTITY_METHODS,
    LOOKBACK_DAYS,
    SUCCESS_STATUSES,
    Assessment,
    Disk,
    TimeWindow,
    failed_assessment,
    transactions_per_io,
    get_redundancy,
    get_tier,
    inactive_assessment,
    expected_disk_hours,
    usage_assessment,
    utc_hour,
)
from pricing_updates.ssd_cap_change.progress import AssessmentProgress
from pricing_updates.ssd_cap_change.retail import (
    TransactionPrice,
    price_assessment,
    prices_for_disks,
)


logger = logging.getLogger(__name__)

VM_RESOURCES = """
Resources
| where type =~ 'microsoft.compute/virtualmachines'
| union (
    ComputeResources
    | where type =~ 'microsoft.compute/virtualmachinescalesets/virtualmachines'
)
""".strip()

ATTACHMENT_QUERY = VM_RESOURCES + "\n" + """
| project ownerId=id,
    ownerAlias=iif(type =~ 'microsoft.compute/virtualmachinescalesets/virtualmachines' and isnotempty(name),
        strcat(tostring(split(tolower(id), '/virtualmachines/')[0]), '/virtualmachines/', tolower(name)), id),
    vmSize=tostring(coalesce(properties.hardwareProfile.vmSize, sku.name)), vmZones=zones,
    osDiskId=tolower(tostring(properties.storageProfile.osDisk.managedDisk.id)),
    attachedDisks=array_concat(pack_array(properties.storageProfile.osDisk),
        coalesce(properties.storageProfile.dataDisks, dynamic([])))
| mv-expand attachedDisk=attachedDisks limit 2000
| extend diskId=tolower(tostring(attachedDisk.managedDisk.id)),
    caching=tostring(attachedDisk.caching)
| where isnotempty(diskId)
| project diskId, ownerId, ownerAlias, vmSize, vmZones, caching,
    diskRole=iif(diskId == osDiskId, 'OS', 'Data')
""".strip()

RECOMMENDATION_INVENTORY_QUERY = f"""
Resources
| where type =~ 'microsoft.compute/disks'
| where sku.name in~ ('StandardSSD_LRS', 'StandardSSD_ZRS')
| project id, name, subscriptionId, resourceGroup, location, tenantId,
    sku, managedBy, zones, properties
| extend diskId=tolower(id)
| join kind=leftouter (
    {ATTACHMENT_QUERY}
    | summarize attachments=make_list(bag_pack(
        'ownerId', ownerId, 'ownerAlias', ownerAlias, 'vmSize', vmSize,
        'vmZones', vmZones, 'caching', caching, 'diskRole', diskRole)),
        cachingModes=make_set(iif(isempty(caching), 'Unknown', caching)),
        diskRoles=make_set(diskRole) by diskId
    | project diskId, attachments, hostCaching=strcat_array(array_sort_asc(cachingModes), ', '),
        diskRole=iif(array_length(diskRoles) == 1, tostring(diskRoles[0]), 'Unknown')
) on diskId
| join kind=leftouter (
    resourcecontainers
    | where type =~ 'microsoft.resources/subscriptions'
    | project subscriptionId, subscriptionName=name
) on subscriptionId
| project id, name, subscriptionId, subscriptionName, resourceGroup, location,
    tenantId, skuName=tostring(sku.name), capacityGiB=properties.diskSizeGB,
    diskState=tostring(properties.diskState), managedBy, hostCaching, diskRole,
    createdAt=tostring(properties.timeCreated),
    lastOwnershipUpdateTime=tostring(properties.LastOwnershipUpdateTime),
    sku, zones, properties, attachments
| order by id asc
""".strip()

DISK_QUERY = f"""
Resources
| where type =~ 'microsoft.compute/disks'
| where sku.name in~ ('StandardSSD_LRS', 'StandardSSD_ZRS')
| project id, name, subscriptionId, resourceGroup, location, tenantId,
    skuName=tostring(sku.name), capacityGiB=properties.diskSizeGB,
    diskState=tostring(properties.diskState), managedBy,
    createdAt=tostring(properties.timeCreated),
    lastOwnershipUpdateTime=tostring(properties.LastOwnershipUpdateTime)
| extend diskId=tolower(id)
| join kind=leftouter (
    {VM_RESOURCES}
    | project osDiskId=tolower(tostring(properties.storageProfile.osDisk.managedDisk.id)),
        attachedDisks=array_concat(
        pack_array(properties.storageProfile.osDisk),
        coalesce(properties.storageProfile.dataDisks, dynamic([])))
    | mv-expand attachedDisk=attachedDisks limit 2000
    | extend diskId=tolower(tostring(attachedDisk.managedDisk.id)),
        caching=tostring(attachedDisk.caching)
    | where isnotempty(diskId)
    | extend diskRole=iif(diskId == osDiskId, 'OS', 'Data')
    | summarize cachingModes=make_set(iif(isempty(caching), 'Unknown', caching)),
        diskRoles=make_set(diskRole) by diskId
    | project diskId, hostCaching=strcat_array(array_sort_asc(cachingModes), ', '),
        diskRole=iif(array_length(diskRoles) == 1, tostring(diskRoles[0]), 'Unknown')
) on diskId
| join kind=leftouter (
    resourcecontainers
    | where type =~ 'microsoft.resources/subscriptions'
    | project subscriptionId, subscriptionName=name
) on subscriptionId
| project id, name, subscriptionId, subscriptionName, resourceGroup, location,
    tenantId, skuName, capacityGiB, diskState, managedBy, hostCaching, diskRole, createdAt,
    lastOwnershipUpdateTime
| order by id asc
""".strip()

REPORT_COLUMNS = (
    "SubscriptionName", "SubscriptionId", "ResourceGroup", "DiskName",
    "DiskResourceId", "Location", "Sku", "Redundancy", "CapacityGiB", "Tier",
    "DiskState", "AttachmentId", "HostCaching", "DiskRole", "CreatedAt", "LastOwnershipUpdateTime",
    "MetricsQueried", "WindowStartUTC", "WindowEndUTC",
    "OldHourlyCap", "NewHourlyCap", "EstimatedIOOperations", "EstimatedTransactions",
    "EstimatedBillableBefore", "EstimatedBillableAfter",
    "AdditionalBillableOperations", "IncreaseFraction", "HoursAboveOldCap",
    "HoursAboveNewCap",
    "MeterId", "EstimatedCostBefore", "EstimatedCostAfter", "CostDifference",
    "ExpectedHours", "ObservedHours", "MissingHours", "CoverageFraction",
    "Status", "Warning",
    "QuantitySource", "InventorySource",
)


def resolve_date_window(
    end_date: date | None = None, *, start_date: date | None = None,
    usage_bounds: tuple[date, date] | None = None, now: datetime | None = None,
) -> TimeWindow:
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    if usage_bounds is not None:
        first, last = usage_bounds
        start = start_date if start_date is not None else first
        end = end_date if end_date is not None else last
        if not first <= start <= last or not first <= end <= last:
            raise ValueError(
                f"Requested dates must be within observed usage dates {first} through {last} "
                "(inclusive); dates are not clipped."
            )
    else:
        end = end_date if end_date is not None else current.date() - timedelta(days=1)
        start = start_date if start_date is not None else end - timedelta(days=LOOKBACK_DAYS - 1)
    if start > end:
        raise ValueError("Start date must be on or before end date")
    if end >= current.date():
        raise ValueError("End date must be before today's UTC date; only complete days are supported")
    return resolve_window(
        datetime.combine(end + timedelta(days=1), datetime.min.time(), timezone.utc),
        start_time=datetime.combine(start, datetime.min.time(), timezone.utc), now=current,
    )


def resolve_window(
    end_time: datetime, *, start_time: datetime,
    now: datetime | None = None,
) -> TimeWindow:
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    end = utc_hour(end_time)
    if end > current.replace(minute=0, second=0, microsecond=0):
        raise ValueError("End time cannot include the current incomplete or a future hour")
    start = utc_hour(start_time)
    window = TimeWindow(start, end)
    if start < current - timedelta(days=93):
        raise ValueError("The full assessment window must fit within 93-day metric retention")
    return window


@dataclass
class RecommendationInventory:
    rows: list[dict] = field(default_factory=list)
    observed_at: datetime | None = None


def collect_inventory(
    credential: TokenCredential, subscription_ids: list[str] | None = None,
    *, recommendation_inventory: RecommendationInventory | None = None,
) -> list[Disk]:
    rows = run_graph_query(
        RECOMMENDATION_INVENTORY_QUERY if recommendation_inventory is not None else DISK_QUERY,
        credential, subscription_ids=subscription_ids,
    )
    observed_at = datetime.now(timezone.utc)
    disks: list[Disk] = []
    seen: set[str] = set()
    for row in rows:
        resource_id = row.get("id")
        subscription_id = row.get("subscriptionId")
        if not isinstance(resource_id, str) or not resource_id:
            raise ValueError("Disk inventory contains a missing resource ID")
        if not isinstance(subscription_id, str) or not subscription_id:
            raise ValueError(f"Disk inventory has no subscription ID: {resource_id}")
        if resource_id.lower() in seen:
            raise ValueError(f"Duplicate disk in inventory: {resource_id}")
        seen.add(resource_id.lower())
        subscription_name = str(row.get("subscriptionName") or "")
        warning = "" if subscription_name else "Subscription display name unavailable."
        if warning:
            logger.warning("%s %s", resource_id, warning)
        disks.append(Disk(
            resource_id=resource_id, name=str(row.get("name") or ""),
            subscription_id=subscription_id, subscription_name=subscription_name,
            resource_group=str(row.get("resourceGroup") or ""),
            location=str(row.get("location") or ""),
            sku=str(row.get("skuName") or ""), capacity_gib=row.get("capacityGiB"),
            state=str(row.get("diskState") or ""),
            managed_by=str(row.get("managedBy") or ""),
            created_at=str(row.get("createdAt") or ""),
            tenant_id=str(row.get("tenantId") or ""), warning=warning,
            last_ownership_update_time=str(row.get("lastOwnershipUpdateTime") or ""),
            host_caching=str(row.get("hostCaching") or "Unknown"),
            disk_role=str(row.get("diskRole") or "Unknown"),
        ))
    if recommendation_inventory is not None:
        recommendation_inventory.rows = rows
        recommendation_inventory.observed_at = observed_at
    return sorted(disks, key=lambda disk: disk.resource_id.lower())


def assess_disks(
    disks: Iterable[Disk], window: TimeWindow, credential: TokenCredential,
    *, max_workers: int = 8,
    query_inactive_disks: bool = False,
    metrics_read_timeout: int = metrics.DEFAULT_METRICS_READ_TIMEOUT,
    retail_prices: Mapping[tuple[str, str], TransactionPrice] | None = None,
    retail_currency: str = "USD",
    skip_unimpacted_from_usage: bool = False,
    estimated_io_size_kib: float | None = None,
    console: Console | None = None,
) -> list[Assessment]:
    if max_workers <= 0:
        raise ValueError("max_workers must be greater than zero")
    if metrics_read_timeout <= 0:
        raise ValueError("metrics_read_timeout must be greater than zero")
    transactions_per_io(estimated_io_size_kib)
    records = list(disks)
    disk_prices = (
        prices_for_disks(records, retail_prices, retail_currency)
        if retail_prices is not None else {}
    )

    def add_prices(items: Iterable[Assessment]) -> list[Assessment]:
        return [
            price_assessment(item, disk_prices[item.disk.resource_id.lower()])
            if retail_prices is not None else item
            for item in items
        ]

    results: list[Assessment] = []
    eligible: list[Disk] = []
    invalid_timestamps = 0
    for disk in records:
        try:
            if not disk.history:
                get_tier(disk.capacity_gib)
                get_redundancy(disk.sku)
        except ValueError as exc:
            results.append(Assessment(
                disk, "Failed", metrics_queried=False, warning=str(exc),
            ))
            continue
        if skip_unimpacted_from_usage:
            unimpacted = usage_assessment(disk, window)
            if unimpacted is not None:
                results.append(unimpacted)
                continue
        inactive = None
        if not query_inactive_disks:
            try:
                inactive = inactive_assessment(disk, window)
            except ValueError as exc:
                invalid_timestamps += 1
                disk = replace(disk, warning=f"{disk.warning} {exc}; querying metrics.".strip())
        if inactive is not None:
            results.append(inactive)
        else:
            eligible.append(disk)
    if invalid_timestamps:
        logger.warning(
            "%d inactive-state disks have invalid ownership timestamps; querying metrics",
            invalid_timestamps,
        )
    results = add_prices(results)
    batches = metrics.build_batches(eligible)
    if query_inactive_disks:
        logger.info("Inactive-disk queries enabled; inactive-state skipping is disabled")
    logger.info(
        "Querying %d disks in %d batches (up to %d per batch); %d inactive disks skipped",
        len(eligible), len(batches), metrics.BATCH_SIZE,
        sum(result.quantity_source == "Assumed zero" and not result.metrics_queried for result in results),
    )
    with AssessmentProgress(
        len(records), len(batches), initial_results=results,
        retail_currency=retail_currency if retail_prices is not None else None, console=console,
    ) as progress:
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {
                executor.submit(
                    metrics.collect_batch_assessments, batch, window, credential, metrics_read_timeout,
                    estimated_io_size_kib=estimated_io_size_kib,
                ): batch
                for batch in batches
            }
            for completed, future in enumerate(as_completed(futures), 1):
                batch = futures[future]
                try:
                    batch_results = future.result()
                except (AzureError, ValueError) as exc:
                    logger.error(
                        "Metrics batch failed (%s / %s, %d disks): %s",
                        batch.subscription_id, batch.location, len(batch.disks), exc,
                    )
                    batch_results = [
                        failed_assessment(disk, str(exc)) for disk in batch.disks
                    ]
                batch_results = add_prices(batch_results)
                results.extend(batch_results)
                progress.update(batch_results, completed)
    no_data = sum(
        result.quantity_source == "Assumed zero" and result.metrics_queried for result in results
    )
    if no_data:
        logger.info("%d disks returned no metric values; zero activity assumed", no_data)
    incomplete = sum(result.status not in SUCCESS_STATUSES for result in results)
    if incomplete:
        logger.warning(
            "%d disks have incomplete assessments; see workbook Status and Warning / Error",
            incomplete,
        )
    return sorted(results, key=lambda result: result.disk.resource_id.lower())


def build_report_frame(
    assessments: Iterable[Assessment], window: TimeWindow,
) -> pd.DataFrame:
    rows = []
    for result in assessments:
        disk = result.disk
        caps = (
            result.tier.caps(result.redundancy)
            if result.tier is not None and result.redundancy is not None
            else (None, None)
        )
        observed = result.observed_hours
        expected = (
            result.expected_hours if result.expected_hours is not None
            else expected_disk_hours(disk, window)
        )
        rows.append({
            "SubscriptionName": disk.subscription_name,
            "SubscriptionId": disk.subscription_id,
            "ResourceGroup": disk.resource_group, "DiskName": disk.name,
            "DiskResourceId": disk.resource_id, "Location": disk.location,
            "Sku": disk.sku, "Redundancy": result.redundancy,
            "CapacityGiB": disk.capacity_gib,
            "Tier": result.tier.name if result.tier else None,
            "DiskState": disk.state, "AttachmentId": disk.managed_by,
            "HostCaching": disk.host_caching,
            "DiskRole": disk.disk_role,
            "CreatedAt": disk.created_at,
            "LastOwnershipUpdateTime": disk.last_ownership_update_time,
            "MetricsQueried": result.metrics_queried,
            "WindowStartUTC": window.start.isoformat(),
            "WindowEndUTC": window.end.isoformat(),
            "OldHourlyCap": caps[0], "NewHourlyCap": caps[1],
            "EstimatedTransactions": result.transactions,
            "EstimatedIOOperations": result.io_operations,
            "EstimatedBillableBefore": result.billable_before,
            "EstimatedBillableAfter": result.billable_after,
            "AdditionalBillableOperations": result.additional,
            "IncreaseFraction": result.increase_fraction,
            "HoursAboveOldCap": result.hours_above_old_cap,
            "HoursAboveNewCap": result.hours_above_new_cap,
            "MeterId": result.meter_id,
            "EstimatedCostBefore": result.estimated_cost_before,
            "EstimatedCostAfter": result.estimated_cost_after,
            "CostDifference": result.cost_difference,
            "ExpectedHours": expected, "ObservedHours": observed,
            "MissingHours": expected - observed
            if observed is not None and result.metrics_queried else None,
            "CoverageFraction": observed / expected
            if observed is not None and result.metrics_queried and expected else None,
            "QuantitySource": result.quantity_source,
            "InventorySource": disk.inventory_source,
            "Status": result.status,
            "Warning": " ".join(
                warning for warning in (disk.warning, result.warning) if warning
            ),
        })
    return pd.DataFrame(rows, columns=list(REPORT_COLUMNS))


def load_business_entity_mapping(
    method: str, credential: TokenCredential,
) -> dict[str, str]:
    return get_business_entity_mapping(
        BUSINESS_ENTITY_METHODS[method], credential=credential,
    )


def enrich_business_entities(
    frame: pd.DataFrame, method: str, credential: TokenCredential,
    *, mapping: dict[str, str] | None = None,
) -> None:
    if mapping is None:
        mapping = load_business_entity_mapping(method, credential)
    add_business_entity_column(frame, mapping)
    unknown = frame["BusinessEntity"] == "Unknown"
    if unknown.any():
        missing = sorted(frame.loc[unknown, "SubscriptionId"].unique())
        logger.warning("Business entity unavailable for subscriptions: %s", ", ".join(missing))
        frame.loc[unknown, "Warning"] = frame.loc[unknown, "Warning"].map(
            lambda warning: (
                f"{warning} Business entity mapping unavailable; reported as Unknown."
            ).strip()
        )


def _wire_object(value: object) -> dict:
    if not isinstance(value, dict):
        raise ValueError("Expected an object in current disk evidence.")
    return value


def _wire_strings(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ValueError("Expected a string array in current disk evidence.")
    return tuple(sorted(set(item for item in value if item)))


def _wire_time(value: object) -> datetime | None:
    if value is None or value == "":
        return None
    try:
        parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError as exc:
        raise recommendations.RecommendationError("CreationUnknown", f"Invalid lifecycle timestamp: {value!r}") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise recommendations.RecommendationError("CreationUnknown", "Lifecycle timestamp has no UTC offset.")
    return parsed.astimezone(timezone.utc)


def _wire_number(value: object) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("Boolean in numeric disk evidence.")
    try:
        number = float(value)
    except (ValueError, TypeError) as exc:
        raise ValueError(f"Invalid numeric disk evidence: {value!r}") from exc
    if not recommendations.finite_number(number):
        raise ValueError(f"Invalid numeric disk evidence: {value!r}")
    return number


def snapshot_from_wire(
    raw: dict, attachments: list[dict], *, observed_at: datetime,
) -> recommendations.DiskSnapshot:
    properties = _wire_object(raw.get("properties", raw))
    creation = _wire_object(properties.get("creationData", properties.get("creation_data")) or {})
    sku = _wire_object(raw.get("sku") or {})
    owners = set(_wire_strings(raw.get(
        "managedByExtended", raw.get(
            "managed_by_extended", properties.get("managedByExtended", properties.get("managed_by_extended")),
        ),
    )))
    owner = raw.get("managedBy", raw.get("managed_by"))
    if owner:
        owners.add(str(owner).lower())
    owners = {item.lower() for item in owners}
    matched_owners: set[str] = set()
    matched_identities: set[tuple[str, str]] = set()
    owners_match = bool(attachments)
    for row in attachments:
        canonical = str(row.get("ownerId") or "").lower()
        alias = str(row.get("ownerAlias") or "").lower()
        identities = {canonical} - {""}
        if (
            "/virtualmachinescalesets/" in canonical and alias
            and canonical.rsplit("/", 1)[0] == alias.rsplit("/", 1)[0]
        ):
            identities.add(alias)
        matches = owners.intersection(identities)
        owners_match &= len(matches) == 1
        matched_owners.update(matches)
        matched_identities.update((owner, canonical) for owner in matches)
    roles = {str(row.get("diskRole") or "Unknown") for row in attachments}
    caching = {str(row.get("caching") or "Unknown") for row in attachments}
    role = next(iter(roles)) if (
        len(roles) == 1 and owners_match and matched_owners == owners
        and len(matched_identities) == len(owners)
    ) else "Unknown"
    mode = next(iter(caching)) if len(caching) == 1 else "Unknown"
    plus = creation.get("performancePlus", creation.get("performance_plus"))
    if plus is None:
        plus = properties.get("performancePlus", properties.get("performance_plus"))
    if plus is None and not any(
        key in source for source in (creation, properties)
        for key in ("performancePlus", "performance_plus")
    ):
        plus = False
    if plus is not None and not isinstance(plus, bool):
        raise ValueError("Invalid performance-plus evidence.")
    shares = _wire_number(properties.get("maxShares", properties.get("max_shares")))
    if shares is not None and (shares != int(shares) or shares < 1):
        raise ValueError("Invalid maxShares in current disk evidence.")
    encryption = _wire_object(properties.get("encryption") or {})
    guest = _wire_object(properties.get("encryptionSettingsCollection", properties.get("encryption_settings_collection")) or {})
    security = _wire_object(properties.get("securityProfile", properties.get("security_profile")) or {})
    vm_sizes = {str(row.get("vmSize") or "") for row in attachments}
    vm_zones = {
        zone for row in attachments for zone in _wire_strings(row.get("vmZones"))
    }
    return recommendations.DiskSnapshot(
        resource_id=str(raw.get("id") or ""), sku=str(sku.get("name") or ""),
        region=str(raw.get("location") or "").lower(),
        capacity_gib=_wire_number(properties.get("diskSizeGB", properties.get("disk_size_gb"))),
        created_at=_wire_time(properties.get("timeCreated", properties.get("time_created"))),
        observed_at=observed_at,
        state=str(properties.get("diskState", properties.get("disk_state")) or ""),
        provisioning_state=str(properties.get("provisioningState", properties.get("provisioning_state")) or ""),
        owners=tuple(sorted(owners)), role=role, caching=mode,
        zones=_wire_strings(raw.get("zones")), vm_zones=tuple(sorted(vm_zones)),
        vm_size=next(iter(vm_sizes)) if len(vm_sizes) == 1 else "",
        configured_iops=_wire_number(properties.get("diskIOPSReadWrite", properties.get("disk_iops_read_write"))),
        configured_throughput=_wire_number(properties.get("diskMBpsReadWrite", properties.get("disk_m_bps_read_write"))),
        performance_plus=plus, max_shares=int(shares) if shares is not None else 1,
        encryption_type=str(encryption.get("type") or ""),
        gallery_origin=bool(creation.get("galleryImageReference", creation.get("gallery_image_reference"))),
        guest_encryption=guest.get("enabled") is True,
        security_type=str(security.get("securityType", security.get("security_type")) or ""),
        bursting_enabled=properties.get("burstingEnabled", properties.get("bursting_enabled")) is True,
        last_ownership_update=_wire_time(properties.get(
            "LastOwnershipUpdateTime",
            properties.get("lastOwnershipUpdateTime", properties.get("last_ownership_update_time")),
        )),
    )


def collect_recommendation_snapshots(
    assessments: list[Assessment], current_inventory: RecommendationInventory,
    report: recommendations.RecommendationReport,
) -> dict[str, recommendations.DiskSnapshot]:
    if not assessments:
        return {}
    if current_inventory.observed_at is None:
        raise ValueError("Recommendation evidence was not collected with the initial disk inventory.")
    eligible_ids = {result.disk.resource_id.lower() for result in assessments}
    inventory: dict[str, dict] = {}
    for row in current_inventory.rows:
        resource_id = row.get("id")
        if not isinstance(resource_id, str) or not resource_id:
            raise ValueError("Current ARG inventory row has no resource ID.")
        key = resource_id.lower()
        if key in eligible_ids:
            if key in inventory:
                raise ValueError(f"Duplicate resource ID in current ARG inventory: {resource_id}")
            inventory[key] = row
    observed_at = current_inventory.observed_at
    snapshots = {}
    for result in assessments:
        key = result.disk.resource_id.lower()
        raw = inventory.get(key)
        if raw is None:
            report.diagnostics.append(recommendations.Diagnostic(
                result.disk.resource_id, "All", "NotFoundInCurrentStandardSSDInventory",
                "Not found in current Standard SSD inventory for the selected scope; "
                "the disk may have changed SKU, be missing, or not be visible in ARG. "
                "This does not establish deletion.",
                evidence_source="Azure Resource Graph",
            ))
            continue
        try:
            attachments = raw.get("attachments")
            if attachments is None:
                attachments = []
            if not isinstance(attachments, list) or any(not isinstance(row, dict) for row in attachments):
                raise ValueError("Invalid attachments in current ARG inventory.")
            snapshot = snapshot_from_wire(raw, attachments, observed_at=observed_at)
            recommendations.current_eligibility(result, snapshot, report.window)
            snapshots[key] = snapshot
        except recommendations.RecommendationError as exc:
            report.diagnostics.append(recommendations.Diagnostic(
                result.disk.resource_id, "All", exc.code, str(exc), evidence_source="Azure Resource Graph",
            ))
        except ValueError as exc:
            report.operational_failure = True
            logger.error("Recommendation ARG evidence failed for %s: %s", result.disk.resource_id, exc)
            report.diagnostics.append(recommendations.Diagnostic(
                result.disk.resource_id, "All", "InvalidCurrentEvidence", str(exc),
                evidence_source="Azure Resource Graph",
            ))
    return snapshots


def collect_recommendations(
    assessments: Iterable[Assessment], window: TimeWindow, credential: TokenCredential,
    *, transaction_prices: Mapping[tuple[str, str], TransactionPrice],
    currency: str, pricesheet_path: str | None = None,
    discount: float | None = None,
    current_inventory: RecommendationInventory,
    pricesheet_source: tuple[pd.DataFrame, PricesheetMetadata] | None = None,
    cache_dir: str | None = None,
) -> recommendations.RecommendationReport:
    report = recommendations.RecommendationReport(window, currency, customer_only=pricesheet_path is not None)
    eligible = []
    for result in assessments:
        try:
            recommendations.assessment_eligibility(result, window)
            eligible.append(result)
        except recommendations.RecommendationError as exc:
            report.diagnostics.append(recommendations.Diagnostic(result.disk.resource_id, "All", exc.code, str(exc)))
    if not eligible:
        logger.info("Premium recommendations: no eligible positive-impact assessments; skipping Azure/pricing calls")
        return report
    report.pricing_metadata = (
        ("Recommendation Current Evidence Source",
         "Initial Standard SSD ARG inventory in the selected subscription scope; "
         "no additional inventory query or per-resource GETs"),
        ("Recommendation Current Evidence Assumption",
         "Presence and configuration in the initial Standard SSD ARG inventory are assumed current; "
         "ARG indexing delay is not independently checked. Absence does not prove deletion."),
    )
    logger.info("Premium recommendations: reusing initial ARG inventory evidence for %d disks", len(eligible))
    try:
        snapshots = collect_recommendation_snapshots(eligible, current_inventory, report)
    except (AzureError, ValueError) as exc:
        logger.error("Premium current ARG inventory failed: %s", exc)
        report.operational_failure = True
        report.diagnostics.extend(
            recommendations.Diagnostic(
                result.disk.resource_id, "All", "CurrentInventoryFailure", str(exc),
                evidence_source="Azure Resource Graph",
            )
            for result in eligible
        )
        return report
    catalog: dict[str, skus.RegionalSkus] = {}
    scopes = {
        (result.disk.subscription_id, snapshots[result.disk.resource_id.lower()].region)
        for result in eligible if result.disk.resource_id.lower() in snapshots
    }
    if not scopes:
        return report
    reference_subscription = min(sub for sub, _ in scopes)
    regions = sorted({region for _, region in scopes})
    region_filter = regions[0] if len(regions) == 1 else None
    report.pricing_metadata += (
        ("Recommendation SKU Reference Subscription", reference_subscription),
        ("Recommendation SKU Listing Scope", region_filter or "All regions; projected locally"),
        ("Recommendation SKU Availability Assumption",
         "Capabilities and restrictions from the reference subscription are assumed identical "
         "for all assessed subscriptions; target-subscription availability is not validated."),
    )
    logger.info(
        "Premium Resource SKUs: one listing from subscription %s (%s); reused across all subscriptions",
        reference_subscription, region_filter or "all regions",
    )
    try:
        sku_rows = skus.collect_resource_skus(credential, reference_subscription, region_filter)
    except (AzureError, ValueError) as exc:
        logger.error("Premium Resource SKUs failed for reference subscription %s: %s", reference_subscription, exc)
        report.operational_failure = True
        report.diagnostics.extend(
            recommendations.Diagnostic(
                result.disk.resource_id, "All", "SkuCollectionFailure",
                f"Reference subscription {reference_subscription}: {exc}",
                evidence_source="Compute Resource SKUs",
            )
            for result in eligible if result.disk.resource_id.lower() in snapshots
        )
        return report
    for region in regions:
        try:
            catalog[region] = skus.parse_resource_skus(sku_rows, region)
        except ValueError as exc:
            logger.error("Premium Resource SKUs projection failed for %s/%s: %s", reference_subscription, region, exc)
            report.operational_failure = True
            report.diagnostics.extend(
                recommendations.Diagnostic(result.disk.resource_id, "All", "SkuCollectionFailure", str(exc))
                for result in eligible
                if result.disk.resource_id.lower() in snapshots
                and snapshots[result.disk.resource_id.lower()].region == region
            )
    del sku_rows
    if not catalog:
        return report
    try:
        book = retail.load_component_prices(
            set(catalog), currency,
            discount=discount if pricesheet_path is None else None,
        )
        if pricesheet_path is not None:
            book, metadata = retail.load_customer_component_prices(
                pricesheet_path, book,
                transaction_meter_ids={price.meter_id for price in transaction_prices.values()},
                source=pricesheet_source,
                cache_dir=cache_dir,
            )
            report.pricing_metadata += (
                ("Recommendation Pricesheet Contract", str(metadata.contract_type)),
                ("Recommendation Pricesheet Start", str(metadata.effective_start_date)),
                ("Recommendation Pricesheet End", str(metadata.effective_end_date)),
            )
    except (requests.RequestException, ValueError, OSError) as exc:
        logger.error("Premium component pricing failed: %s", exc)
        report.operational_failure = True
        report.diagnostics.extend(
            recommendations.Diagnostic(result.disk.resource_id, "All", "PricingSourceFailure", str(exc))
            for result in eligible if result.disk.resource_id.lower() in snapshots
        )
        return report
    reused_transactions: dict[str, TransactionPrice] = {}
    for result in eligible:
        snapshot = snapshots.get(result.disk.resource_id.lower())
        if snapshot is None or snapshot.region not in catalog:
            continue
        regional = catalog[snapshot.region]
        snapshot = replace(snapshot, premium_io=regional.premium_io.get(snapshot.vm_size))
        rates = [transaction_prices.get(key) for key in retail.pricing_keys_for_disk(result.disk)]
        if not rates or any(rate is None or rate.currency != currency for rate in rates):
            report.diagnostics.append(recommendations.Diagnostic(
                result.disk.resource_id, "All", "MissingTransactionPrice", "Reused transaction price provenance is unavailable.",
            ))
            continue
        recommendation, diagnostics = recommendations.recommend_disk(
            result, snapshot, regional.disks, book, window,
            transaction_customer_complete=all(rate is not None and not rate.public_fallback for rate in rates),
            transaction_references=tuple(
                f"{'Retail fallback' if rate.public_fallback else 'Customer' if pricesheet_path else 'Retail'}:"
                f"{rate.meter_id}:{rate.currency}"
                for rate in rates if rate is not None
            ),
        )
        report.diagnostics.extend(diagnostics)
        if recommendation is not None:
            report.rows.append(recommendation)
            for rate in rates:
                if rate is not None:
                    reused_transactions[rate.meter_id] = rate
            report.diagnostics.append(recommendations.Diagnostic(
                result.disk.resource_id, "All", "ScenarioAssumptions", recommendation.warnings,
                outcome="Warning", observed_at=snapshot.observed_at.isoformat(),
            ))
            for candidate in (recommendation.v1, recommendation.v2):
                if candidate is not None:
                    report.diagnostics.append(recommendations.Diagnostic(
                        result.disk.resource_id, candidate.configuration.family,
                        "ManualPrerequisites", candidate.configuration.caveats, outcome="Warning",
                        observed_at=snapshot.observed_at.isoformat(),
                    ))
    report.operational_failure |= any(
        diagnostic.code in ("InvalidPrice", "InvalidPriceUnit", "ConflictingPrice", "PricingSourceMismatch")
        for diagnostic in report.diagnostics
    )
    report.rows.sort(key=lambda row: (-(row.standard_after - row.best.cost), row.current.resource_id.lower()))
    report.pricing_metadata += tuple(
        (
            f"Reused Transaction Price {meter}",
            f"{rate.currency}; price per operation={rate.price_per_operation:.15g}; "
            f"source unit={rate.unit_of_measure}; source rate={rate.unit_price:.15g}; "
            f"effective={rate.effective_start.isoformat()}; public fallback={rate.public_fallback}",
        )
        for meter, rate in sorted(reused_transactions.items())
    )
    report.diagnostics.sort(key=lambda item: (item.resource_id.lower(), item.family, item.code, item.reason))
    counts = pd.Series([item.code for item in report.diagnostics]).value_counts().to_dict()
    logger.info("Premium recommendations: %d disks; diagnostic counts: %s", len(report.rows), counts)
    return report


V1_COLUMNS = (
    "v1 SKU", "v1 Target GiB", "v1 Billed Performance Tier", "v1 Performance Plus",
    "v1 Provisioned IOPS", "v1 Provisioned MB/s",
)
V2_COLUMNS = (
    "v2 SKU", "v2 Target GiB", "v2 Provisioned IOPS", "v2 Provisioned MB/s",
    "v2 Required Host Caching", "v2 Capacity Cost - Period", "v2 IOPS Cost - Period",
    "v2 Throughput Cost - Period",
)
FAMILY_COST_COLUMNS = (
    "Cost - Period", "Cost - Monthly Equivalent", "Saving Before - Period",
    "Saving After - Period", "Saving Before - Monthly Equivalent",
    "Saving After - Monthly Equivalent", "Pricing Reference", "Validation / Caveats",
)
RECOMMENDATION_COLUMNS = (
    "Subscription Name", "Subscription ID", "Resource Group", "Disk Name",
    "Disk Resource ID", "Disk Role", "Region", "Redundancy",
    "Current Provisioned GiB", "Current Capacity Tier", "Required Baseline IOPS",
    "Required Baseline MB/s", "Current Host Caching", "Current Performance Plus",
    "Current Evidence Timestamp UTC", "Historical Configuration Scenario",
    "Period Start UTC", "Period End UTC (exclusive)", "Assessed Hours", "Currency",
    "Standard Capacity Cost - Period", "Transaction Cost Before - Period",
    "Transaction Cost After - Period", "Standard Total Before - Period",
    "Standard Total After - Period", "Standard Total Before - Monthly Equivalent",
    "Standard Total After - Monthly Equivalent", *V1_COLUMNS,
    *(f"v1 {column}" for column in FAMILY_COST_COLUMNS), *V2_COLUMNS,
    *(f"v2 {column}" for column in FAMILY_COST_COLUMNS),
    "Best Family", "Best Saving After - Monthly Equivalent",
    "Current Pricing Reference", "Common Warnings",
)
RECOMMENDATION_SUMMARY_COLUMNS = (
    "Current Configuration", "Premium SSD Recommendation",
    "Premium SSD Saving - Monthly Equivalent", "Best Premium Recommendation",
    "Best Premium Saving - Monthly Equivalent",
)


def _premium_configuration_label(config: recommendations.Configuration) -> str:
    if config.family == "v1":
        plus = "; Performance Plus" if config.performance_plus else ""
        return f"Premium SSD {config.tier} ({config.capacity_gib:g} GiB; {config.redundancy}{plus})"
    return (
        f"Premium SSD v2 ({config.capacity_gib:g} GiB; {config.iops:g} IOPS; "
        f"{config.throughput:g} MB/s; {config.redundancy})"
    )


def build_recommendation_frame(
    report: recommendations.RecommendationReport, assessment_frame: pd.DataFrame,
) -> pd.DataFrame:
    columns = list((
        *RECOMMENDATION_COLUMNS[:4], *RECOMMENDATION_SUMMARY_COLUMNS,
        *RECOMMENDATION_COLUMNS[4:],
    ))
    entities = None
    if "BusinessEntity" in assessment_frame.columns:
        columns.insert(columns.index("Subscription ID"), "Business Entity")
        entities = dict(zip(
            assessment_frame["DiskResourceId"].str.lower(), assessment_frame["BusinessEntity"],
        ))
    monthly = recommendations.MONTHLY_HOURS / report.window.expected_hours
    rows = []
    for row in report.rows:
        disk, current = row.assessment.disk, row.current
        record = dict(zip(RECOMMENDATION_COLUMNS[:27], (
            disk.subscription_name, disk.subscription_id, disk.resource_group, disk.name,
            disk.resource_id, current.role, current.region, current.redundancy,
            current.capacity_gib, get_tier(current.capacity_gib).name, row.required_iops,
            row.required_throughput, current.caching, current.performance_plus,
            current.observed_at.isoformat(), row.warnings,
            report.window.start.isoformat(), report.window.end.isoformat(),
            report.window.expected_hours, report.currency, row.standard_capacity.cost,
            row.assessment.estimated_cost_before, row.assessment.estimated_cost_after,
            row.standard_before, row.standard_after,
            row.standard_before * monthly, row.standard_after * monthly,
        )))
        if entities is not None:
            record["Business Entity"] = entities.get(disk.resource_id.lower(), "Unknown")
        for family, candidate in (("v1", row.v1), ("v2", row.v2)):
            if candidate is None:
                continue
            config = candidate.configuration
            if family == "v1":
                record.update(zip(V1_COLUMNS, (
                    config.sku, config.capacity_gib, config.tier, config.performance_plus,
                    config.iops, config.throughput,
                )))
            else:
                record.update(zip(V2_COLUMNS, (
                    config.sku, config.capacity_gib, config.iops, config.throughput,
                    config.caching, *(component.cost for component in candidate.components),
                )))
            before, after = row.standard_before - candidate.cost, row.standard_after - candidate.cost
            record.update(zip((f"{family} {column}" for column in FAMILY_COST_COLUMNS), (
                candidate.cost, candidate.cost * monthly, before, after,
                before * monthly, after * monthly, candidate.reference, config.caveats,
            )))
        record.update({
            "Current Configuration": (
                f"Standard SSD {get_tier(current.capacity_gib).name} "
                f"({current.capacity_gib:g} GiB; {current.redundancy}"
                f"{'; Performance Plus' if current.performance_plus else ''})"
            ),
            "Premium SSD Recommendation": (
                _premium_configuration_label(row.v1.configuration) if row.v1 is not None else None
            ),
            "Premium SSD Saving - Monthly Equivalent": (
                (row.standard_after - row.v1.cost) * monthly if row.v1 is not None else None
            ),
            "Best Premium Recommendation": _premium_configuration_label(row.best.configuration),
            "Best Premium Saving - Monthly Equivalent": (row.standard_after - row.best.cost) * monthly,
            "Best Family": row.best.configuration.family,
            "Best Saving After - Monthly Equivalent": (row.standard_after - row.best.cost) * monthly,
            "Current Pricing Reference": "; ".join((row.standard_capacity.price.reference, *row.transaction_references)),
            "Common Warnings": row.warnings,
        })
        rows.append(record)
    return pd.DataFrame(rows, columns=columns)


def build_recommendation_diagnostics(report: recommendations.RecommendationReport) -> pd.DataFrame:
    return pd.DataFrame([
        (
            item.resource_id, item.family, item.outcome, item.code, item.reason,
            item.evidence_source, item.observed_at, item.meter_ids,
            "Customer only (no fallback)" if report.customer_only else "Public retail",
        )
        for item in report.diagnostics
    ], columns=[
        "DiskResourceId", "Family", "Outcome", "ReasonCode", "Reason",
        "EvidenceSource", "EvidenceTimestampUTC", "RequiredMeterIds", "PricingMode",
    ])
