"""Supported reservation shapes and documented consumption-meter attributes."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Literal

import pandas as pd

from core.region_translation import RegionVocabulary, to_meter_region_value, uniformize_location_values
from core.units_of_measure import get_quantity
from pricing_updates.shared.pricing_rules import PRICE_INCREASE_BY_REGION


Family = Literal["Blob / ADLS", "Files Hot/Cool", "Files Premium", "Premium SSD", "ANF"]
RI_FAMILIES: dict[str, Family] = {
    "premium ssd managed disks": "Premium SSD",
    "storage reserved capacity": "Blob / ADLS",
    "azure netapp files reserved capacity": "ANF",
    "files reserved capacity": "Files Hot/Cool",
    "premium files reserved capacity": "Files Premium",
}
BLOB_SUBCATEGORIES = {
    "blob storage", "tiered block blob", "general block blob v2",
    "general block blob v2 hierarchical namespace",
    "azure data lake storage gen2 flat namespace",
    "azure data lake storage gen2 hierarchical namespace",
}


@dataclass(frozen=True, order=True)
class Eligibility:
    family: Family
    region: str
    tier: str
    redundancy: str


@dataclass(frozen=True)
class Classification:
    eligibility: Eligibility | None
    status: str
    reason: str = ""


@dataclass(frozen=True)
class Offer:
    eligibility: Eligibility
    months: int
    capacity: float
    label: str
    total_price: float
    references: tuple[str, ...]
    offer_id: str = ""


def text(value: object) -> str:
    return "" if pd.isna(value) else str(value).strip()


def billing_unit(unit: str) -> str:
    return re.sub(r"\s*/\s*", "/", unit.strip())


def supported_billing_unit(family: Family, unit: str) -> bool:
    dimension = (
        r"(?:GiB|TiB|PiB)/Hour" if family == "ANF"
        else r"/Month" if family == "Premium SSD"
        else r"(?:GB|TB|PB|GiB|TiB|PiB)/Month"
    )
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*" + dimension, billing_unit(unit))
    return bool(match and math.isfinite(float(match[1])) and float(match[1]) > 0)


def canonical_regions(values: pd.Series) -> dict[str, str | None]:
    labels = sorted({text(value) for value in values} - {""})
    return dict(zip(
        labels,
        uniformize_location_values(labels, target=RegionVocabulary.METER_REGION, strict=False),
        strict=True,
    ))


def candidate_meter_names() -> list[str]:
    return sorted({
        *(f"{tier} {redundancy} Data Stored" for tier in ("Hot", "Cool", "Archive")
          for redundancy in ("LRS", "ZRS", "GRS", "RA-GRS", "GZRS", "RA-GZRS")),
        *(f"Premium {redundancy} Provisioned" for redundancy in ("LRS", "ZRS")),
        *(f"{size} LRS Disk" for size in ("P30", "P40", "P50", "P60", "P70", "P80")),
        *(f"{tier} {kind}" for tier in ("Standard", "Premium", "Ultra") for kind in ("Capacity", "Snapshots")),
    })


def consumption(
    category: str, subcategory: str, name: str, unit: str, region: str,
) -> Classification:
    if region not in PRICE_INCREASE_BY_REGION:
        return Classification(None, "Outside affected regions")
    sub = subcategory.casefold()
    family: Family | None = None
    tier = redundancy = ""
    expected = ""
    match = re.fullmatch(r"(Hot|Cool|Archive) (LRS|ZRS|GRS|RA-GRS|GZRS|RA-GZRS) Data Stored", name)
    if sub in BLOB_SUBCATEGORIES and match:
        family, tier, redundancy = "Blob / ADLS", *match.groups()
        expected = "1 GB/Month"
    match = re.fullmatch(r"(Hot|Cool) (LRS|ZRS|GRS|GZRS) Data Stored", name)
    if sub == "files v2" and match:
        family, tier, redundancy = "Files Hot/Cool", *match.groups()
        expected = "1 GB/Month"
    match = re.fullmatch(r"Premium (LRS|ZRS) Provisioned", name)
    if sub == "premium files" and match:
        family, tier, redundancy = "Files Premium", "Premium", match[1]
        expected = "1 GB/Month"
    match = re.fullmatch(r"(P30|P40|P50|P60|P70|P80) LRS Disk", name)
    if sub == "premium ssd managed disks" and match:
        family, tier, redundancy = "Premium SSD", match[1], "LRS"
        expected = "1/Month"
    match = re.fullmatch(r"(Standard|Premium|Ultra) Capacity", name)
    if category.casefold() == "azure netapp files" and sub == "azure netapp files" and match:
        family, tier = "ANF", match[1]
        expected = "1 GiB/Hour"
    if family is not None:
        key = Eligibility(family, region, tier, redundancy)
        if not supported_billing_unit(family, unit):
            return Classification(key, "Review", f"Expected compatible {expected} billing dimensions; observed {unit}.")
        return Classification(key, "Eligible")
    if category.casefold() == "azure netapp files" and sub == "azure netapp files" and re.fullmatch(r"(Standard|Premium|Ultra) Snapshots", name):
        return Classification(None, "Review", "Separate ANF snapshot-meter eligibility is not established.")
    return Classification(None, "Not reservable", "Not supported base-capacity usage.")


def reservation_shape(row: pd.Series, region: str) -> tuple[Eligibility, int, float, str] | None:
    sub = text(row["MeterSubCategory"])
    product = text(row["Product"])
    if re.search(r"[_ ]v8\b", sub, re.IGNORECASE):
        return None
    if sub.casefold() not in RI_FAMILIES:
        return None
    parts = product.split(", ")
    duration = re.search(r"(?:, | - )([13]) Years?$", product)
    term = text(row["Term"]).upper()
    if term:
        if term == "P10Y":
            return None
        if term not in {"P1Y", "P3Y"}:
            raise ValueError(f"Unrecognized reservation term {term}: {product}")
        months = {"P1Y": 12, "P3Y": 36}[term]
        if duration and int(duration[1]) * 12 != months:
            raise ValueError(f"Term conflicts with Product: {product}")
    elif duration:
        months = int(duration[1]) * 12
    else:
        raise ValueError(f"Cannot establish reservation term: {product}")
    family: Family
    tier = redundancy = ""
    label = ""
    if sub.casefold() == "premium ssd managed disks":
        match = re.fullmatch(r"(P30|P40|P50|P60|P70|P80)(?: LRS)?", parts[1]) if len(parts) >= 4 else None
        if not match or months != 12:
            return None
        tier, family, redundancy, capacity, label = match[1], "Premium SSD", "LRS", 1.0, "1 disk"
    elif sub.casefold() in {"storage reserved capacity", "azure netapp files reserved capacity"}:
        if len(parts) < 4:
            raise ValueError(f"Unrecognized reservation product: {product}")
        match = re.fullmatch(r"(Hot|Cool|Archive|Standard|Premium|Ultra) - (100 TB|1 PB|100 TiB|1 PiB)", parts[1])
        if not match:
            return None
        tier, label = match.groups()
        family = "ANF" if sub.casefold().startswith("azure netapp") else "Blob / ADLS"
        if family == "Blob / ADLS":
            redundancy = parts[2]
            if tier not in {"Hot", "Cool", "Archive"}:
                raise ValueError(f"Unsupported Blob reservation tier: {product}")
        elif tier not in {"Standard", "Premium", "Ultra"}:
            raise ValueError(f"Unsupported ANF reservation tier: {product}")
        binary_label = label.replace("TB", "TiB").replace("PB", "PiB")
        capacity = get_quantity(binary_label, 1, "1 GiB")
        label = binary_label
    elif sub.casefold() in {"files reserved capacity", "premium files reserved capacity"}:
        if len(parts) < 4:
            raise ValueError(f"Unrecognized Files reservation: {product}")
        match = re.fullmatch(r"(Hot|Cool|Premium)_(LRS|ZRS|GRS|GZRS)_(?:Data_Stored|Provisioned)_(10 TB|100 TB|10 TiB|100 TiB)", parts[1])
        if not match:
            raise ValueError(f"Unrecognized Files reservation: {product}")
        tier, redundancy, label = match.groups()
        family = "Files Premium" if tier == "Premium" else "Files Hot/Cool"
        label = label.replace("TB", "TiB")
        capacity = get_quantity(label, 1, "1 GiB")
    else:
        return None
    product_region = to_meter_region_value(parts[-2], strict=False)
    if product_region != region:
        raise ValueError(f"Reservation Product region differs from MeterRegion: {product}")
    return Eligibility(family, region, tier, redundancy), months, capacity, label
