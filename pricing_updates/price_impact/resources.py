"""Resource-level non-reservation impact selection and consolidation."""

from __future__ import annotations

import logging
import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

import pandas as pd

from core.usage_data import DERIVED_COLUMN_DEFINITIONS
from pricing_updates.price_impact import impact

logger = logging.getLogger(__name__)

ResourceGrouping = Literal["none", "business-entity", "subscription", "resource-group"]
GROUPING_COLUMNS: dict[ResourceGrouping, list[str]] = {
    "none": [],
    "business-entity": ["BusinessEntity"],
    "subscription": ["SubscriptionId"],
    "resource-group": ["SubscriptionId", "ResourceGroupName"],
}
VALUE_COLUMNS = [*impact.SUMMARY_IMPACT_COLUMNS, "Total Impact"]


@dataclass(frozen=True)
class ResourceImpactOptions:
    group_by: ResourceGrouping = "subscription"
    coverage_percent: float = 80
    absolute_threshold: float | None = None

    def __post_init__(self) -> None:
        if self.group_by not in GROUPING_COLUMNS:
            raise ValueError(f"Unknown resource grouping: {self.group_by!r}.")
        if not math.isfinite(self.coverage_percent) or not 0 < self.coverage_percent <= 100:
            raise ValueError("Resource coverage percentage must be greater than 0 and at most 100.")
        if self.absolute_threshold is not None and (
            not math.isfinite(self.absolute_threshold) or self.absolute_threshold < 0
        ):
            raise ValueError("Resource absolute threshold must be finite and nonnegative.")


@dataclass(frozen=True)
class ResourceImpactResult:
    rows: pd.DataFrame
    options: ResourceImpactOptions
    totals: dict[str, float]
    individual_resources: int
    consolidated_resources: int
    unattributed_buckets: int
    individual_coverage_percent: float


def _single_or_multiple(values: pd.Series) -> str:
    unique = values.dropna().unique()
    return str(unique[0]) if len(unique) == 1 else "Multiple"


def _resource_rows(storage: pd.DataFrame, vm: pd.DataFrame) -> pd.DataFrame:
    extra = ("ResourceId", "ResourceGroupName")
    for report in (storage, vm):
        if not report.empty and not set(extra).issubset(report.columns):
            raise ValueError("Resource impact requires ResourceId and ResourceGroupName usage columns.")
    selected = impact._impact_summary_input(
        storage, vm, extra_identity_columns=extra,
    ).reindex(columns=[
        *(["BusinessEntity"] if "BusinessEntity" in storage or "BusinessEntity" in vm else []),
        "SubscriptionId", "SubscriptionName", *extra, "_ImpactType", "CostImpact",
    ])
    for column in ("SubscriptionId", "ResourceId", "ResourceGroupName"):
        selected[column] = impact.normalize_identifier(selected[column]).fillna("")
    selected["ResourceId"] = selected["ResourceId"].str.rstrip("/")
    selected["ResourceGroupName"] = selected["ResourceGroupName"].replace("", "Unknown")
    selected["SubscriptionName"] = selected["SubscriptionName"].astype("string").fillna("Unknown")
    if "BusinessEntity" in selected:
        selected["BusinessEntity"] = selected["BusinessEntity"].astype("string").fillna("Unknown")
    selected["_UnattributedGroup"] = selected["ResourceGroupName"].where(
        selected["ResourceId"].eq(""), "",
    )
    identity = ["SubscriptionId", "ResourceId", "_UnattributedGroup"]
    values = selected.groupby(
        [*identity, "_ImpactType"], dropna=False, observed=True,
    )["CostImpact"].sum().unstack("_ImpactType", fill_value=0)
    values = values.reindex(columns=impact.SUMMARY_IMPACT_COLUMNS, fill_value=0)
    attributes = ["SubscriptionName", "ResourceGroupName"]
    if "BusinessEntity" in selected:
        attributes.insert(0, "BusinessEntity")
    rows = values.join(
        selected.drop_duplicates(identity).set_index(identity)[attributes]
    ).reset_index().drop(columns="_UnattributedGroup")
    rows.columns.name = None
    rows = rows.loc[rows[impact.SUMMARY_IMPACT_COLUMNS].ne(0).any(axis=1)].copy()
    rows["Total Impact"] = rows[impact.SUMMARY_IMPACT_COLUMNS].sum(axis=1)
    rows["_Magnitude"] = rows[impact.SUMMARY_IMPACT_COLUMNS].abs().sum(axis=1)
    rows["ResourceName"] = rows["ResourceId"].str.rsplit("/", n=1).str[-1]
    resource_type = DERIVED_COLUMN_DEFINITIONS["ResourceType"]["compute"](rows)
    malformed = rows["ResourceId"].ne("") & (
        resource_type.isna() | ~resource_type.astype("string").str.fullmatch(r"[^/]+/[^/]+", na=False)
    )
    if malformed.any():
        logger.warning(
            "[resources] %d resource IDs have no parseable resource type.",
            malformed.sum(),
        )
    rows["ResourceType"] = resource_type.astype("string").mask(malformed).fillna("Unknown")
    unattributed = rows["ResourceId"].eq("")
    rows["RowType"] = unattributed.map({True: "Unattributed usage", False: "Resource"})
    rows.loc[unattributed, "ResourceName"] = "Unattributed usage"
    rows["ResourceCount"] = (~unattributed).astype(int)
    return rows.sort_values(
        ["_Magnitude", "SubscriptionId", "ResourceId", "ResourceGroupName"],
        ascending=[False, True, True, True], kind="stable",
    ).reset_index(drop=True)


def _check_totals(actual: pd.Series, expected: dict[str, float]) -> None:
    # Allow accumulation noise, never material redistribution between resources.
    for column in VALUE_COLUMNS:
        if not math.isclose(float(actual[column]), expected[column], rel_tol=1e-10, abs_tol=1e-7):
            raise ValueError(
                f"Resource impact does not reconcile for {column}: "
                f"{actual[column]} versus {expected[column]}."
            )


def build_resource_impact(
    storage: pd.DataFrame,
    vm: pd.DataFrame,
    *,
    options: ResourceImpactOptions,
    reference_storage: pd.DataFrame,
    reference_vm: pd.DataFrame,
) -> ResourceImpactResult:
    if options.group_by == "business-entity" and (
        "BusinessEntity" not in storage or "BusinessEntity" not in vm
    ):
        raise ValueError("Business-entity resource grouping requires business-entity enrichment.")
    rows = _resource_rows(storage, vm)
    reference = impact.build_impact_summaries(reference_storage, reference_vm)[0].iloc[-1]
    totals = {column: float(reference[column]) for column in VALUE_COLUMNS}
    _check_totals(rows[VALUE_COLUMNS].sum(), totals)
    keep = pd.Series(True, index=rows.index)
    group_columns = GROUPING_COLUMNS[options.group_by]
    if group_columns and options.coverage_percent < 100 and not rows.empty:
        grouped = rows.groupby(group_columns, dropna=False, observed=True)["_Magnitude"]
        before = grouped.cumsum() - rows["_Magnitude"]
        keep = before.lt(grouped.transform("sum") * options.coverage_percent / 100)
        if options.absolute_threshold is not None and options.absolute_threshold > 0:
            keep |= rows["_Magnitude"].ge(options.absolute_threshold)
        keep |= rows["RowType"].eq("Unattributed usage")
    individual = rows.loc[keep].copy()
    rest = rows.loc[~keep]
    magnitude = float(rows["_Magnitude"].sum())
    coverage = float(individual["_Magnitude"].sum()) / magnitude * 100 if magnitude else 100.0
    individual_count = int(individual["ResourceCount"].sum())
    consolidated_count = int(rest["ResourceCount"].sum())
    unattributed_count = int(individual["RowType"].eq("Unattributed usage").sum())
    if not rest.empty:
        aggregations: dict[str, str | Callable[[pd.Series], str]] = {
            **dict.fromkeys(VALUE_COLUMNS, "sum"),
            "ResourceCount": "sum",
            "ResourceType": _single_or_multiple,
        }
        for column in ("BusinessEntity", "SubscriptionName"):
            if column in rest and column not in group_columns:
                aggregations[column] = _single_or_multiple
        other = rest.groupby(
            group_columns, dropna=False, observed=True, as_index=False,
        ).agg(aggregations)
        for column in ("SubscriptionId", "ResourceGroupName"):
            if column not in other:
                other[column] = "Multiple"
        other["ResourceName"] = "Other resources (" + other["ResourceCount"].astype(str) + ")"
        other["ResourceId"] = ""
        other["RowType"] = "Other resources"
        individual = pd.concat([individual, other], ignore_index=True)
    columns = [
        *(["BusinessEntity"] if "BusinessEntity" in rows else []),
        "SubscriptionName", "SubscriptionId", "ResourceGroupName",
        "ResourceName", "ResourceType", "ResourceId",
        *VALUE_COLUMNS, "ResourceCount", "RowType",
    ]
    output = individual.reindex(columns=columns).sort_values(
        ["Total Impact", "SubscriptionId", "ResourceId", "ResourceGroupName"],
        ascending=[False, True, True, True], kind="stable",
    ).reset_index(drop=True)
    _check_totals(output[VALUE_COLUMNS].sum(), totals)
    return ResourceImpactResult(
        rows=output, options=options, totals=totals,
        individual_resources=individual_count,
        consolidated_resources=consolidated_count,
        unattributed_buckets=unattributed_count,
        individual_coverage_percent=coverage,
    )
