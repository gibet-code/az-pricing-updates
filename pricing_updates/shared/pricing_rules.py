"""Shared regional price increases and EA/MCA PAYG price-protection rules."""

from __future__ import annotations

from enum import Enum
from typing import Literal

import pandas as pd

from core.units_of_measure import get_unit_price


PRICE_INCREASE_BY_REGION = {
    "EU North": 17,
    "EU West": 9,
    "FR Central": 11,
    "FR South": 11,
    "NO East": 9,
    "NO West": 9,
    "AP Southeast": 8,
}

BasePriceCandidate = tuple[str, float]
BasePriceCandidatesByKey = dict[
    tuple[str, ...],
    list[BasePriceCandidate],
]


class BasePricePolicy(Enum):
    CURRENT_USAGE_PROTECTION = "current_usage_protection"
    RI_PAYG_FALLBACK = "ri_payg_fallback"


def normalize_identifier(values: pd.Series) -> pd.Series:
    normalized = values.astype("string").str.strip().str.casefold()
    return normalized.mask(normalized.eq(""))


def validate_base_price_columns(
    usage_report: pd.DataFrame,
    pricesheet: pd.DataFrame,
    contract_type: Literal["ea", "mca"],
    *,
    policy: BasePricePolicy,
    context: str,
) -> None:
    """Validate required pricing fields without selecting or converting prices."""
    required_usage_columns = {
        "MeterId",
        "PricingModel",
        "UnitOfMeasure",
        "Quantity",
    }
    if contract_type == "ea":
        required_usage_columns.add("OfferId")
    elif policy == BasePricePolicy.CURRENT_USAGE_PROTECTION:
        required_usage_columns.add("ProductOrderName")
    missing_usage_columns = required_usage_columns.difference(
        usage_report.columns
    )
    if missing_usage_columns:
        raise ValueError(
            f"{context} report is missing required pricing columns: "
            + ", ".join(sorted(missing_usage_columns))
        )

    required_pricesheet_columns = {
        "MeterId",
        "PriceType",
        "UnitOfMeasure",
        "BasePrice",
    }
    if contract_type == "ea":
        required_pricesheet_columns.add("OfferId")
    missing_pricesheet_columns = required_pricesheet_columns.difference(
        pricesheet.columns
    )
    if missing_pricesheet_columns:
        raise ValueError(
            f"{context} pricesheet is missing required pricing columns: "
            + ", ".join(sorted(missing_pricesheet_columns))
        )


def _build_base_price_candidates(
    pricesheet: pd.DataFrame,
    contract_type: Literal["ea", "mca"],
) -> tuple[
    BasePriceCandidatesByKey,
    dict[str, list[BasePriceCandidate]],
]:
    prices = pricesheet.copy()
    prices["_MeterIdKey"] = normalize_identifier(prices["MeterId"])
    prices["_PriceTypeKey"] = normalize_identifier(prices["PriceType"])
    if contract_type == "ea":
        prices["_OfferIdKey"] = normalize_identifier(prices["OfferId"])

    candidate_columns = ["_MeterIdKey"]
    if contract_type == "ea":
        candidate_columns.append("_OfferIdKey")
    candidate_columns.extend(["UnitOfMeasure", "BasePrice"])
    consumption = prices.loc[
        prices["_PriceTypeKey"].eq("consumption"),
        candidate_columns,
    ]

    candidates_by_key: BasePriceCandidatesByKey = {}
    for row in consumption.itertuples(index=False, name=None):
        *raw_key, unit, base_price = row
        if (
            any(pd.isna(value) for value in raw_key)
            or pd.isna(unit)
            or pd.isna(base_price)
        ):
            continue
        key = tuple(str(value) for value in raw_key)
        candidates_by_key.setdefault(key, []).append(
            (str(unit), float(base_price))
        )

    candidates_by_meter: dict[str, list[BasePriceCandidate]] = {}
    for key, candidates in candidates_by_key.items():
        candidates_by_meter.setdefault(key[0], []).extend(candidates)
    return candidates_by_key, candidates_by_meter


def _select_base_price_candidates(
    contract_type: Literal["ea", "mca"],
    meter_id: str,
    offer_id: object,
    product_order_name: object,
    candidates_by_key: BasePriceCandidatesByKey,
    candidates_by_meter: dict[str, list[BasePriceCandidate]],
    *,
    policy: BasePricePolicy,
) -> tuple[list[BasePriceCandidate], bool, str | None]:
    if contract_type == "ea":
        candidates = (
            candidates_by_meter.get(meter_id, [])
            if pd.isna(offer_id)
            else candidates_by_key.get(
                (meter_id, str(offer_id)),
                [],
            )
        )
        choose_highest = policy == BasePricePolicy.CURRENT_USAGE_PROTECTION
        return candidates, choose_highest, None

    if policy == BasePricePolicy.RI_PAYG_FALLBACK:
        return candidates_by_meter.get(meter_id, []), False, None

    choose_highest, unavailable_status = _select_mca_plan_price_strategy(
        product_order_name
    )
    if unavailable_status is not None:
        return [], False, "Unsupported Plan"
    assert choose_highest is not None
    return candidates_by_meter.get(meter_id, []), choose_highest, None


def _select_mca_plan_price_strategy(
    product_order_name: object,
) -> tuple[bool | None, str | None]:
    if pd.isna(product_order_name) or not str(product_order_name).strip():
        return None, "Unsupported Plan"
    normalized_plan = str(product_order_name).strip().casefold()
    return (
        normalized_plan
        in {
            "azure plan",
            "microsoft azure plan",
        },
        None,
    )


def _convert_base_price_candidates(
    candidates: list[BasePriceCandidate],
    usage_unit: str,
    meter_id: str,
    *,
    choose_highest: bool,
    context: str,
) -> float | None:
    converted: list[float] = []
    for pricesheet_unit, base_price in candidates:
        try:
            converted.append(
                get_unit_price(
                    pricesheet_unit,
                    base_price,
                    usage_unit,
                )
            )
        except ValueError as exc:
            raise ValueError(
                f"Cannot convert {context} pricesheet UnitOfMeasure "
                f"{pricesheet_unit!r} to usage UnitOfMeasure "
                f"{usage_unit!r} for MeterId {meter_id!r}."
            ) from exc
    if not converted:
        return None
    return max(converted) if choose_highest else min(converted)


def add_base_prices_in_usage_unit(
    usage_report: pd.DataFrame,
    pricesheet: pd.DataFrame,
    contract_type: Literal["ea", "mca"],
    *,
    policy: BasePricePolicy,
    context: str,
) -> pd.DataFrame:
    """Select and convert PAYG BasePrice into each usage row's unit."""
    validate_base_price_columns(
        usage_report,
        pricesheet,
        contract_type,
        policy=policy,
        context=context,
    )
    candidates_by_key, candidates_by_meter = _build_base_price_candidates(
        pricesheet,
        contract_type,
    )

    result = usage_report.copy()
    meter_ids = normalize_identifier(result["MeterId"])
    usage_units = result["UnitOfMeasure"].astype("string").str.strip()
    pricing_models = (
        result["PricingModel"].astype("string").str.strip().str.casefold()
    )
    requires_on_demand = policy == BasePricePolicy.CURRENT_USAGE_PROTECTION
    offer_ids = (
        normalize_identifier(result["OfferId"])
        if contract_type == "ea"
        else pd.Series(pd.NA, index=result.index, dtype="string")
    )
    product_order_names = (
        result["ProductOrderName"].astype("string").str.strip()
        if contract_type == "mca" and requires_on_demand
        else pd.Series(pd.NA, index=result.index, dtype="string")
    )
    converted_values: list[object] = []
    selection_statuses: list[str] = []
    for meter_id, offer_id, product_order_name, usage_unit, pricing_model in zip(
        meter_ids,
        offer_ids,
        product_order_names,
        usage_units,
        pricing_models,
    ):
        if requires_on_demand and pricing_model != "ondemand":
            converted_values.append(pd.NA)
            selection_statuses.append("Not Applicable - Non-Consumption")
            continue
        if pd.isna(meter_id) or pd.isna(usage_unit):
            converted_values.append(pd.NA)
            selection_statuses.append("BasePrice Unavailable")
            continue
        meter_id_value = str(meter_id)
        candidates, choose_highest, unavailable_status = (
            _select_base_price_candidates(
                contract_type,
                meter_id_value,
                offer_id,
                product_order_name,
                candidates_by_key,
                candidates_by_meter,
                policy=policy,
            )
        )
        if unavailable_status is not None:
            converted_values.append(pd.NA)
            selection_statuses.append(unavailable_status)
            continue
        converted = _convert_base_price_candidates(
            candidates,
            str(usage_unit),
            meter_id_value,
            choose_highest=choose_highest,
            context=context,
        )
        if converted is None:
            converted_values.append(pd.NA)
            selection_statuses.append("BasePrice Unavailable")
            continue
        converted_values.append(converted)
        selection_statuses.append("Available")

    result["BasePriceInUsageUnitPAYG"] = pd.Series(
        pd.array(converted_values, dtype="Float64"),
        index=result.index,
    )
    result["_BasePriceSelectionStatus"] = pd.Series(
        selection_statuses,
        index=result.index,
        dtype="string",
    )
    return result
