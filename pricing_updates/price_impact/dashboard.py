"""Experimental monthly impact data and additive workbook dashboard generation."""

from __future__ import annotations

import argparse
import logging
import shutil
from dataclasses import replace
from pathlib import Path

import pandas as pd

from core.usage_data import UsageMetadata
from pricing_updates.price_impact import impact, ri_evolution
from pricing_updates.price_impact.dashboard_package import add_dashboard
from pricing_updates.price_impact.ri_evolution import PriceEvolutionResult

logger = logging.getLogger(__name__)

DATA_COLUMNS = [
    "ForecastMonth", "ForecastEndMonth", "ImpactStartMonth",
    "FiscalYear", "ImpactScope", "ImpactType",
    "BusinessEntity", "SubscriptionId", "SubscriptionName", "Service",
    "Region", "VMSize", "PricingModel", "FallbackPolicy", "SourceLineId",
    "MeterId", "MeterName", "ReservationId", "ProductOrderId",
    "ReservationName", "ReservationExpirationDate", "ChargeType",
    "ReferenceMonthlyCost", "ProjectedMonthlyCost", "MonthlyImpact",
    "UnpricedCohortCount", "Traceability",
]
IMPACT_TYPES = {
    "Region Price Update": "Regional",
    "v1-v2 Price Update": "v1-v2",
    "No Impact": "No announced update - renewal only",
}


def _compact_ri_details(details: pd.DataFrame) -> pd.DataFrame:
    """Combine only consecutive months with identical source, policy and pricing."""
    details = details.sort_values(
        ["SourceLineId", "FallbackPolicy", "ForecastMonth"], kind="stable",
    ).copy()
    details["ForecastMonth"] = pd.to_datetime(details["ForecastMonth"])
    details["ForecastEndMonth"] = pd.to_datetime(
        details.get("ForecastEndMonth", details["ForecastMonth"])
    )
    month_numbers = (
        details["ForecastMonth"].dt.year * 12 + details["ForecastMonth"].dt.month
    )
    end_month_numbers = (
        details["ForecastEndMonth"].dt.year * 12
        + details["ForecastEndMonth"].dt.month
    )
    continues = month_numbers.sub(end_month_numbers.shift()).eq(1)
    for column in (
        "SourceLineId", "FallbackPolicy", "ReferenceMonthlyCost",
        "ProjectedMonthlyCost", "UnpricedCohortCount", "ImpactDriver",
    ):
        current = details[column]
        previous = current.shift()
        equal = current.isna() & previous.isna()
        present = current.notna() & previous.notna()
        equal.loc[present] = current.loc[present].eq(previous.loc[present])
        continues &= equal
    intervals = (~continues).cumsum().rename("_Interval")
    grouped = details.groupby(intervals, sort=False)
    compact = grouped.first()
    compact["ForecastEndMonth"] = grouped["ForecastEndMonth"].last()
    compact["ImpactStartMonth"] = compact["ForecastMonth"]
    return compact.reset_index(drop=True)


def build_dashboard_data(
    storage: pd.DataFrame,
    vms: pd.DataFrame,
    forecast: PriceEvolutionResult,
    *,
    reservation_inventory: pd.DataFrame | None = None,
) -> pd.DataFrame:
    """Keep non-RI lines once; retain each distinct RI pricing interval."""
    if forecast.reservation_details is None:
        raise ValueError("Impact Explorer requires reservation-grain RI projections.")
    details = _compact_ri_details(forecast.reservation_details)
    frames: list[pd.DataFrame] = []
    row_count = len(details)
    for service, source in (("Storage", storage), ("Virtual Machines", vms)):
        if source.empty:
            continue
        non_ri = ~source["PricingModel"].astype("string").str.strip().str.casefold().eq(
            "reservation"
        ).fillna(False)
        costs = pd.to_numeric(source["CostImpact"], errors="raise")
        selected = source.loc[non_ri & costs.notna() & costs.ne(0)].copy()
        if selected.empty:
            continue
        row_count += len(selected)
        if row_count > ri_evolution.EXCEL_MAX_DATA_ROWS:
            raise ValueError("Impact Explorer data exceeds the Excel worksheet row limit.")
        selected["MonthlyImpact"] = costs.loc[selected.index]
        selected["ReferenceMonthlyCost"] = pd.to_numeric(
            selected["CostInPricingCurrency"], errors="raise",
        )
        if selected["ReferenceMonthlyCost"].isna().any():
            raise ValueError("Impact Explorer non-RI baseline costs are missing.")
        selected["ImpactScope"] = "Non-RI"
        selected["Service"] = service
        selected["ImpactType"] = (
            "Regional" if service == "Storage" else selected["Impact"].map(IMPACT_TYPES)
        )
        selected["Region"] = selected.get("UniformizedMeterRegion", "Unknown")
        selected["FallbackPolicy"] = "Not applicable"
        selected["SourceLineId"] = [
            f"{service}-{number + 1}" for number in range(len(selected))
        ]
        selected["Traceability"] = "Usage line"
        selected["UnpricedCohortCount"] = 0
        selected["ForecastMonth"] = forecast.forecast_start
        selected["ForecastEndMonth"] = forecast.forecast_end
        selected["ImpactStartMonth"] = ri_evolution.PRICE_EVOLUTION_EFFECTIVE_MONTH
        selected["ProjectedMonthlyCost"] = (
            selected["ReferenceMonthlyCost"] + selected["MonthlyImpact"]
        )
        frames.append(selected.reindex(columns=DATA_COLUMNS))

    details["ImpactScope"] = "RI"
    details["ImpactType"] = details["ImpactClassification"].map(IMPACT_TYPES)
    if details["ImpactType"].isna().any():
        raise ValueError("Impact Explorer found an unsupported RI impact classification.")
    details["Service"] = "Virtual Machines"
    details["PricingModel"] = "Reservation"
    details["MonthlyImpact"] = (
        details["ProjectedMonthlyCost"] - details["ReferenceMonthlyCost"]
    ).mask(details["UnpricedCohortCount"].gt(0))
    details["Traceability"] = "Reservation usage line"
    missing_identity = details["ReservationId"].isna() | details[
        "ReservationId"
    ].astype("string").str.strip().eq("")
    details.loc[missing_identity, "Traceability"] = "Reservation identity unavailable"
    if missing_identity.any():
        logger.warning(
            "[workbook] Impact Explorer has %d RI projection rows without reservation "
            "identity; these remain visible as identity unavailable.",
            int(missing_identity.sum()),
        )
    if reservation_inventory is not None and "Name" in reservation_inventory:
        inventory = reservation_inventory.copy()
        for column, key in (
            ("Reservation Id", "_ReservationIdKey"),
            ("Reservation order Id", "_ProductOrderIdKey"),
        ):
            inventory[key] = impact.normalize_identifier(
                inventory[key] if key in inventory else inventory[column]
            )
        details["_ReservationIdKey"] = impact.normalize_identifier(details["ReservationId"])
        details["_ProductOrderIdKey"] = impact.normalize_identifier(details["ProductOrderId"])
        details = details.merge(
            inventory[["_ReservationIdKey", "_ProductOrderIdKey", "Name"]],
            on=["_ReservationIdKey", "_ProductOrderIdKey"],
            how="left",
            validate="many_to_one",
        ).rename(columns={"Name": "ReservationName"})
    frames.append(details.reindex(columns=DATA_COLUMNS))
    result = pd.concat(frames, ignore_index=True)
    if result["ImpactType"].isna().any():
        raise ValueError("Impact Explorer found an unsupported non-RI impact classification.")
    for column in ("ForecastMonth", "ForecastEndMonth", "ImpactStartMonth"):
        result[column] = pd.to_datetime(result[column]).dt.strftime("%Y-%m")
    fiscal_years = {
        month: ri_evolution._price_evolution_fiscal_period(
            pd.Timestamp(month), forecast.fiscal_year_start_month,
        )[0]
        for month in pd.concat(
            [result["ForecastMonth"], result["ForecastEndMonth"]]
        ).unique()
    }
    result["FiscalYear"] = [
        fiscal_years[start] if fiscal_years[start] == fiscal_years[end]
        else f"{fiscal_years[start]} to {fiscal_years[end]}"
        for start, end in zip(result["ForecastMonth"], result["ForecastEndMonth"])
    ]
    result["ReservationExpirationDate"] = pd.to_datetime(
        result["ReservationExpirationDate"], errors="raise",
    ).dt.strftime("%Y-%m-%d")
    for column in DATA_COLUMNS:
        if column not in (
            "ReferenceMonthlyCost", "ProjectedMonthlyCost", "MonthlyImpact",
            "UnpricedCohortCount",
        ):
            result[column] = result[column].fillna("Unknown")
    if len(result) > ri_evolution.EXCEL_MAX_DATA_ROWS:
        raise ValueError("Impact Explorer data exceeds the Excel worksheet row limit.")
    return result


def _forecast_from_workbook(
    sheets: dict[str, pd.DataFrame],
) -> tuple[PriceEvolutionResult, str]:
    assumptions = sheets["RI Evolution Assumptions"].set_index("Assumption")["Value"]
    metadata_values = sheets["Non-RI Pricing Impact"].iloc[:7, :2].dropna()
    metadata = dict(metadata_values.itertuples(index=False, name=None))
    usage_metadata = UsageMetadata(
        usage_start_date=pd.Timestamp(assumptions["Usage start"]),
        usage_end_date=pd.Timestamp(assumptions["Usage end"]),
    )
    fiscal_start = pd.to_datetime(
        str(assumptions["Fiscal year start month"]), format="%B",
    ).month
    contract_type = str(metadata["Contract Type"]).lower()
    if contract_type not in ("ea", "mca"):
        raise ValueError(f"Unsupported workbook contract type: {contract_type!r}.")
    result = ri_evolution.build_price_evolution(
        sheets["Virtual Machines"],
        sheets["VM Pricesheet"],
        usage_metadata,
        horizon_months=int(assumptions["Horizon months"]),
        fiscal_year_start_month=fiscal_start,
        contract_type=contract_type,
        price_protection_enabled=assumptions["PAYG price protection"] == "Enabled",
        include_reservation_details=True,
    )
    original = sheets["RI Projection Details"].copy()
    original["ForecastMonth"] = pd.to_datetime(original["ForecastMonth"])
    dimensions = ri_evolution.PRICE_EVOLUTION_DIMENSIONS
    for frame in (original, result.projection):
        for column in dimensions:
            if column != "ForecastMonth":
                frame[column] = frame[column].astype("string").fillna("Unknown")
    rebuilt = result.projection.set_index(dimensions)
    expected = original.set_index(dimensions)
    missing = expected.index.difference(rebuilt.index)
    extra = rebuilt.index.difference(expected.index)
    if len(extra):
        raise ValueError("Rebuilt RI projections contain groups absent from the source report.")
    common = expected.index.intersection(rebuilt.index)
    for column in ri_evolution.PRICE_EVOLUTION_MEASURES:
        left, right = expected.loc[common, column], rebuilt.loc[common, column]
        equal = (left.isna() & right.isna()) | (
            left.notna() & right.notna() & (left - right).abs().le(0.00001)
        )
        if not equal.all():
            raise ValueError(
                f"Rebuilt RI {column} differs from the original report; "
                "regenerate from the original usage instead."
            )
    if len(missing):
        unavailable = expected.loc[missing].reset_index()
        unavailable["SourceLineId"] = [
            f"Unavailable-{number + 1}" for number in range(len(unavailable))
        ]
        unavailable["ReservationId"] = pd.NA
        unavailable["ProductOrderId"] = pd.NA
        unavailable["ReservationExpirationDate"] = pd.NaT
        result = replace(
            result,
            reservation_details=pd.concat(
                [result.reservation_details, unavailable], ignore_index=True,
            ),
        )
        logger.warning(
            "[workbook] %d original RI groups have no retained usage detail; their "
            "original totals are preserved with reservation identity unavailable. "
            "Rerun the main report on original usage for complete traceability.",
            len(missing),
        )
    return result, str(metadata["Pricing Currency"])


def main(argv: list[str] | None = None) -> int:
    """Add the prototype to a copy of an existing report, preserving original parts."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workbook", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.workbook.resolve() == args.output.resolve():
        parser.error("--output must differ from the input workbook.")
    logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(message)s")
    sheets = pd.read_excel(
        args.workbook,
        sheet_name=[
            "Non-RI Pricing Impact", "Storage", "Virtual Machines", "Reservations",
            "VM Pricesheet", "RI Projection Details", "RI Evolution Assumptions",
        ],
    )
    forecast, currency = _forecast_from_workbook(sheets)
    dataset = build_dashboard_data(
        sheets["Storage"], sheets["Virtual Machines"], forecast,
        reservation_inventory=sheets["Reservations"],
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(args.workbook, args.output)
    add_dashboard(
        args.output, dataset, pricing_currency=currency,
        fiscal_year_start_month=forecast.fiscal_year_start_month,
    )
    logger.info("[complete] Wrote Impact Explorer to %s", args.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
