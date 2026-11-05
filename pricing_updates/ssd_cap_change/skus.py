"""Recommendation-only adapter for a shared reference-subscription SKU catalog."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Mapping

from azure.core.credentials import TokenCredential
from azure.mgmt.compute import ComputeManagementClient

from pricing_updates.ssd_cap_change.recommendations import DiskSku


@dataclass(frozen=True)
class RegionalSkus:
    disks: tuple[DiskSku, ...]
    premium_io: Mapping[str, bool] = field(default_factory=dict)


def capability_number(capabilities: Mapping[str, str], name: str) -> float | None:
    value = capabilities.get(name)
    if value is None:
        return None
    try:
        number = float(value)
    except (ValueError, TypeError) as exc:
        raise ValueError(f"Invalid Resource SKU capability {name}: {value!r}") from exc
    if not math.isfinite(number) or number < 0:
        raise ValueError(f"Invalid Resource SKU capability {name}: {value!r}")
    return number


def parse_resource_skus(rows: list[dict], region: str) -> RegionalSkus:
    """Keep the reference project's capability names, not its unchecked defaults."""
    disks: dict[tuple[str, str], DiskSku] = {}
    premium_io: dict[str, bool] = {}
    for row in rows:
        resource_type = str(row.get("resourceType", "")).lower()
        if resource_type not in ("disks", "virtualmachines"):
            continue
        locations = row.get("locations") or []
        infos = row.get("locationInfo") or []
        regional = [info for info in infos if str(info.get("location", "")).lower() == region]
        if region not in {str(location).lower() for location in locations} and not regional:
            continue
        capabilities: dict[str, str] = {}
        for item in row.get("capabilities") or []:
            name, value = item.get("name"), item.get("value")
            if not isinstance(name, str) or not isinstance(value, str):
                raise ValueError("Malformed Resource SKU capability.")
            if name in capabilities and capabilities[name] != value:
                raise ValueError(f"Conflicting Resource SKU capability {name}.")
            capabilities[name] = value
        name, tier = str(row.get("name", "")), str(row.get("size", ""))
        if resource_type == "virtualmachines":
            value = capabilities.get("PremiumIO", "").lower()
            if value in ("true", "false"):
                if name in premium_io and premium_io[name] != (value == "true"):
                    raise ValueError(f"Conflicting PremiumIO capability for {name}.")
                premium_io[name] = value == "true"
            continue
        family = {
            "StandardSSD_LRS": "Standard", "StandardSSD_ZRS": "Standard",
            "Premium_LRS": "v1", "Premium_ZRS": "v1", "PremiumV2_LRS": "v2",
        }.get(name)
        if family is None:
            continue
        zones = {str(zone) for info in regional for zone in (info.get("zones") or [])}
        restricted, restricted_zones, reasons = False, set(), set()
        for restriction in row.get("restrictions") or []:
            info = restriction.get("restrictionInfo") or {}
            kind = str(restriction.get("type", "")).lower()
            values = restriction.get("values") or []
            scope = info.get("locations") or (values if kind == "location" else [])
            if scope and region not in {str(value).lower() for value in scope}:
                continue
            reasons.add(str(restriction.get("reasonCode") or "Restriction"))
            if kind == "zone" and info.get("zones"):
                restricted_zones.update(str(zone) for zone in info["zones"])
            else:
                restricted = True
        number = lambda key: capability_number(capabilities, key)
        if family == "v2":
            required = (
                "MinSizeGiB", "MinIOpsReadWrite", "MinBandwidthMBpsReadWrite",
                "MaxIopsPerGiBReadWrite",
            )
            if any(number(key) is None for key in required):
                raise ValueError(f"Incomplete Premium SSD v2 constraints in {region}.")
            sku = DiskSku(
                name, "P", "v2", region, "LRS", number("MaxSizeGiB"),
                number("MaxIOpsReadWrite"), number("MaxBandwidthMBpsReadWrite"),
                min_gib=number("MinSizeGiB"), min_iops=number("MinIOpsReadWrite"),
                min_throughput=number("MinBandwidthMBpsReadWrite"),
                iops_per_gib=number("MaxIopsPerGiBReadWrite"),
                zones=tuple(sorted(zones)), restricted=restricted,
                restricted_zones=tuple(sorted(restricted_zones)),
                restriction_reason=", ".join(sorted(reasons)),
            )
        else:
            if not tier or tier[0] != ("E" if family == "Standard" else "P"):
                raise ValueError(f"Missing/unexpected disk Resource SKU size for {name}.")
            sku = DiskSku(
                name, tier, family, region, name.rsplit("_", 1)[-1],
                number("MaxSizeGiB"), number("MaxIOps"), number("MaxBandwidthMBps"),
                plus_iops=number("MaxIOpsPerformancePlus"),
                plus_throughput=number("MaxBandwidthMBpsPerformancePlus"),
                zones=tuple(sorted(zones)), restricted=restricted,
                restricted_zones=tuple(sorted(restricted_zones)),
                restriction_reason=", ".join(sorted(reasons)),
            )
        key = name, tier
        if key in disks and disks[key] != sku:
            raise ValueError(f"Conflicting disk SKU {key} in {region}.")
        disks[key] = sku
    return RegionalSkus(tuple(disks[key] for key in sorted(disks)), premium_io)


def collect_resource_skus(
    credential: TokenCredential, subscription_id: str, region: str | None = None,
) -> list[dict]:
    """Traverse one listing; leave multi-region projection to the pure parser."""
    with ComputeManagementClient(credential, subscription_id) as client:
        listing = (
            client.resource_skus.list(filter=f"location eq '{region}'")
            if region is not None else client.resource_skus.list()
        )
        return [sku.as_dict() for sku in listing]
