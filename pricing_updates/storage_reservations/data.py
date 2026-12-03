"""Load canonical core data and construct auditable, isolated demand pools."""

from __future__ import annotations

import calendar
import logging
import math
from dataclasses import dataclass, field
from datetime import date
from typing import Literal

import numpy as np
import pandas as pd

from core import business_entity, pricesheet, usage_data
from core.azure_auth import CredentialSource, create_auth_context
from core._sources_common import ColumnFilter
from pricing_updates.shared.cli import BUSINESS_ENTITY_METHODS
from pricing_updates.shared.pricing_rules import (
    PRICE_INCREASE_BY_REGION,
    BasePricePolicy,
    add_base_prices_in_usage_unit,
)
from pricing_updates.storage_reservations.catalog import (
    RI_FAMILIES, Eligibility, Offer, candidate_meter_names, canonical_regions, consumption, reservation_shape, text,
)
from pricing_updates.storage_reservations.pricing import (
    Band, DailyReplay, Stream, capacity_quantity, normalize_rate,
)


Scope = Literal["all", "subscriptions", "business-entity"]
Contract = Literal["ea", "mca"]


@dataclass(frozen=True, order=True)
class PoolKey:
    account: str
    profile: str
    currency: str
    scope: str
    pricing_context: str
    eligibility: Eligibility


@dataclass
class Pool:
    key: PoolKey
    streams: list[Stream] = field(default_factory=list)
    offers: list[Offer] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)
    incomplete_terms: set[int] = field(default_factory=set)

    def replay(self) -> DailyReplay:
        return DailyReplay(tuple(self.streams))


@dataclass
class Prepared:
    pools: list[Pool]
    diagnostics: list[dict[str, object]]
    inputs: dict[str, object]
    reference_month: date
    usage_metadata: usage_data.UsageMetadata | None = None
    pricesheet_metadata: pricesheet.PricesheetMetadata | None = None


def _identifier(value: object) -> str:
    return text(value).rstrip("/").split("/")[-1].casefold()


def validate_month(start: object, end: object, observed: pd.Series) -> date:
    first = pd.Timestamp(start)
    last = pd.Timestamp(end)
    if pd.isna(first) or pd.isna(last):
        raise ValueError("Core usage metadata has no source date bounds; verify the export date columns.")
    first, last = first.normalize(), last.normalize()
    if first.to_period("M") != last.to_period("M"):
        raise ValueError("Usage input must contain exactly one complete calendar month.")
    days = calendar.monthrange(first.year, first.month)[1]
    if first.day != 1 or last.day != days:
        raise ValueError("Partial-month usage is not supported.")
    expected = set(pd.date_range(first, periods=days))
    if set(pd.to_datetime(observed).dt.normalize().unique()) != expected:
        raise ValueError("Usage input has missing calendar days or unexpected dates.")
    return first.date()


def entity_mapping(
    method: str | None, *, source: CredentialSource = "azure-cli",
    tenant_id: str | None = None,
) -> dict[str, str] | None:
    if method is None:
        return None
    if method not in BUSINESS_ENTITY_METHODS:
        raise ValueError(f"Unsupported business entity method {method!r}; choose from {', '.join(BUSINESS_ENTITY_METHODS)}.")
    with create_auth_context(source=source, tenant_id=tenant_id) as auth:
        logging.info("Authentication %s", auth.description)
        return business_entity.get_business_entity_mapping(
            BUSINESS_ENTITY_METHODS[method], credential=auth.credential,
        )


def _latest(frame: pd.DataFrame, keys: list[str], purchase_date: date) -> pd.DataFrame:
    result = frame.copy()
    dates = pd.to_datetime(result["EffectiveStartDate"], errors="raise")
    if dates.isna().any():
        raise ValueError("Pricesheet has missing effective start dates.")
    result["_start"] = dates
    result = result.loc[dates.dt.date.le(purchase_date)].copy()
    if result.empty:
        return result
    latest = result.groupby(keys, dropna=False, observed=True)["_start"].transform("max")
    return result.loc[result["_start"].eq(latest)].drop(columns="_start")


def prepare(
    usage_path: str, pricesheet_path: str, scope: Scope, purchase_date: date,
    *, mapping: dict[str, str] | None = None, price_protection: bool = False,
    cache_dir: str | None = None, subscriptions: list[str] | None = None,
) -> Prepared:
    if subscriptions is not None and scope != "subscriptions":
        raise ValueError("Subscription filtering requires subscriptions scope.")
    if purchase_date >= date(2027, 2, 1):
        raise ValueError("Reference RI-price protection assumes purchase before 2027-02-01; supply an earlier scenario purchase date.")
    contract = pricesheet.get_contract_type(pricesheet_path)
    if contract not in ("ea", "mca"):
        raise ValueError("Unrecognized pricesheet contract.")
    if usage_data.get_contract_type(usage_path) != contract:
        raise ValueError("Usage and pricesheet contracts differ.")
    usage_columns = [
        "Date", "MeterId", "MeterCategory", "MeterSubCategory", "MeterName",
        "MeterRegion", "UnitOfMeasure", "Quantity", "PricingModel", "ChargeType",
        "ResourceId", "SubscriptionId", "BillingAccountId", "PricingCurrency", "CostInPricingCurrency",
    ]
    usage_columns += ["OfferId"] if contract == "ea" else ["BillingProfileId", "ProductOrderName"]
    category_filter = {"MeterCategory": ColumnFilter(("Storage", "Azure NetApp Files"), op="in")}
    # Discover raw aliases before predicate pushdown, including EA city labels.
    calendar_rows, metadata = usage_data.load_usage_details(
        usage_path, columns=["Date", "MeterRegion"],
        deduplicate=True, cache_path_directory=cache_dir, return_metadata=True,
    )
    month = validate_month(metadata.usage_start_date, metadata.usage_end_date, calendar_rows["Date"])
    days = calendar.monthrange(month.year, month.month)[1]
    raw_regions = canonical_regions(calendar_rows["MeterRegion"])
    affected_labels = [raw for raw, canonical in raw_regions.items() if canonical in PRICE_INCREASE_BY_REGION]
    usage_filter = {
        **category_filter,
        "MeterRegion": ColumnFilter(tuple(affected_labels), op="in"),
        "MeterName": ColumnFilter(tuple(candidate_meter_names()), op="in"),
    }
    if subscriptions is not None:
        usage_filter["SubscriptionId"] = ColumnFilter(tuple(subscriptions), op="iin")
    logging.info("Loading daily Storage / ANF usage with core.usage_data.")
    if affected_labels:
        usage = usage_data.load_usage_details(
            usage_path, columns=usage_columns,
            filters=usage_filter, cache_path_directory=cache_dir,
        )
    else:
        logging.info("No affected-region labels in this complete usage export; no eligible demand.")
        usage = pd.DataFrame(columns=usage_columns)
    price_columns = [
        "MeterId", "MeterName", "MeterCategory", "MeterSubCategory", "MeterRegion",
        "Product", "ProductId", "SkuId", "UnitOfMeasure", "UnitPrice", "BasePrice",
        "Term", "PriceType", "EffectiveStartDate", "EffectiveEndDate",
    ]
    price_columns += (
        ["EnrollmentNumber", "OfferId", "CurrencyCode", "IncludedQuantity"]
        if contract == "ea" else
        ["BillingAccountId", "BillingProfileId", "Currency", "TierMinimumUnits"]
    )
    logging.info("Loading customer consumption AND reservation prices with core.pricesheet.")
    prices, price_metadata = pricesheet.load_pricesheet(
        pricesheet_path, columns=price_columns, filters=category_filter,
        cache_path_directory=cache_dir, return_metadata=True,
    )
    for frame in (usage, prices):
        frame["MeterId"] = frame["MeterId"].map(_identifier)
        regions = canonical_regions(frame["MeterRegion"])
        frame["_region"] = frame["MeterRegion"].map(lambda value: regions.get(text(value)))
    usage["_account"] = usage["BillingAccountId"].map(_identifier)
    prices["_account"] = prices["EnrollmentNumber" if contract == "ea" else "BillingAccountId"].map(_identifier)
    for frame in (usage, prices):
        frame["_profile"] = frame["BillingProfileId"].map(_identifier) if contract == "mca" else ""
    usage["_currency"] = usage["PricingCurrency"].map(lambda value: text(value).upper())
    prices["_currency"] = prices["CurrencyCode" if contract == "ea" else "Currency"].map(lambda value: text(value).upper())
    usage["_context"] = usage["OfferId"].map(_identifier) if contract == "ea" else usage["ProductOrderName"].map(text)
    prices["_offer"] = prices["OfferId"].map(_identifier) if contract == "ea" else ""
    if contract == "ea":
        prices["TierMinimumUnits"] = 0.0
    history_keys = [
        "_account", "_profile", "_currency", "_offer", "MeterId", "ProductId",
        "SkuId", "PriceType", "Term", "UnitOfMeasure", "TierMinimumUnits",
    ]
    prices = _latest(prices, history_keys, purchase_date)
    diagnostics: list[dict[str, object]] = []
    pools: dict[PoolKey, Pool] = {}
    classification_columns = ["MeterCategory", "MeterSubCategory", "MeterName", "UnitOfMeasure", "_region"]
    attributes = usage[classification_columns].drop_duplicates()
    classifications = {
        tuple(row): consumption(*(text(value) for value in row))
        for row in attributes.itertuples(index=False, name=None)
    }
    usage["_classification"] = [
        classifications[tuple(row)]
        for row in usage[classification_columns].itertuples(index=False, name=None)
    ]
    selected = usage["_classification"].map(lambda value: value.eligibility is not None).astype(bool)
    # Reservation-covered usage is deliberately not additional purchasable demand.
    selected &= usage["PricingModel"].map(lambda value: text(value).casefold() == "ondemand").astype(bool)
    selected &= usage["ChargeType"].map(lambda value: text(value).casefold() == "usage").astype(bool)
    relevant = usage.loc[selected].copy()
    for meter, group in usage.loc[~selected, ["MeterId", "MeterName", "_classification"]].groupby("MeterId", observed=True):
        classification = group["_classification"].iloc[0]
        diagnostics.append({
            "Status": classification.status if classification.eligibility is None else "Already covered / non-usage",
            "MeterId": meter, "MeterName": text(group["MeterName"].iloc[0]),
            "Rows": len(group), "Reason": classification.reason,
        })
    del usage
    if scope == "business-entity" and mapping is None:
        raise ValueError("Business-entity scope requires a business entity mapping source.")
    if mapping is not None:
        business_entity.add_business_entity_column(relevant, mapping)
    unmapped_subscriptions = 0
    unmapped_rows = 0
    if scope == "business-entity":
        missing = relevant["BusinessEntity"].map(
            lambda value: not text(value) or text(value).casefold() == business_entity.DEFAULT_UNKNOWN_VALUE.casefold(),
        ).astype(bool)
        if missing.any():
            unmapped_rows = int(missing.sum())
            for subscription, group in relevant.loc[missing].groupby("SubscriptionId", dropna=False, observed=True):
                subscription_id = text(subscription) or "<missing SubscriptionId>"
                unmapped_subscriptions += 1
                reason = "No business entity mapping; subscription does not participate in recommendations or cost baselines."
                logging.warning(
                    "Subscription %s is excluded from storage reservation recommendations and cost baselines: "
                    "no business entity mapping (%d eligible usage row(s)).",
                    subscription_id, len(group),
                )
                diagnostics.append({
                    "Status": "Subscription excluded", "SubscriptionId": subscription_id,
                    "Rows": len(group), "Reason": reason,
                })
            relevant = relevant.loc[~missing].copy()
    relevant["_scope"] = (
        relevant["SubscriptionId"].map(_identifier) if scope == "subscriptions"
        else relevant["BusinessEntity"] if scope == "business-entity" else "All usage scope"
    )
    if relevant["_account"].eq("").any() or relevant["_currency"].eq("").any():
        raise ValueError("Eligible usage lacks a billing account or pricing currency.")
    if contract == "mca" and relevant["_profile"].eq("").any():
        raise ValueError("Eligible MCA usage lacks a billing profile.")
    if scope == "subscriptions" and relevant["_scope"].eq("").any():
        raise ValueError("Eligible usage lacks a subscription.")
    relevant["_key"] = [
        PoolKey(account, profile, currency, scope_name, context, classification.eligibility)
        for account, profile, currency, scope_name, context, classification in zip(
            relevant["_account"], relevant["_profile"], relevant["_currency"],
            relevant["_scope"], relevant["_context"], relevant["_classification"], strict=True,
        )
    ]
    price_groups = {
        key: frame for key, frame in prices.groupby(
            ["_account", "_profile", "_currency", "MeterId"], dropna=False, observed=True,
        )
    } if price_protection else {}
    empty_prices = prices.iloc[:0]
    dimensions = ["_key", "SubscriptionId", "MeterId", "ResourceId", "UnitOfMeasure"]
    for (key, _, meter, resource, unit), group in relevant.groupby(dimensions, dropna=False, observed=True, sort=False):
        pool = pools.setdefault(key, Pool(key))
        classification = group["_classification"].iloc[0]
        error = classification.reason if classification.status != "Eligible" else ""
        quantities = pd.to_numeric(group["Quantity"], errors="raise")
        costs = pd.to_numeric(group["CostInPricingCurrency"], errors="raise")
        if quantities.isna().any() or not np.isfinite(quantities.astype(float)).all():
            error = "Missing or nonfinite usage quantity; adjustments require review."
        elif costs.isna().any() or not np.isfinite(costs.astype(float)).all():
            error = "Missing or nonfinite observed usage cost; adjustments require review."
        if not error:
            daily_quantities = quantities.groupby(pd.to_datetime(group["Date"]).dt.normalize()).sum(min_count=1)
            total_quantity = math.fsum(float(value) for value in daily_quantities)
            total_cost = math.fsum(float(value) for value in costs)
            if daily_quantities.lt(0).any() or not np.isfinite(daily_quantities.astype(float)).all():
                error = "Negative or nonfinite net daily usage quantity; adjustments require review."
            elif total_cost < 0:
                error = "Negative net observed usage cost; adjustments require review."
            elif total_quantity == 0 and total_cost != 0:
                error = "Observed nonzero cost with zero net monthly usage quantity; cannot derive an effective rate."
        if not text(resource):
            error = "ResourceId missing; the observed-rate billing stream cannot be identified."
        if not error and total_quantity == 0:
            diagnostics.append({
                "Status": "No demand", "Pool": str(key), "MeterId": meter,
                "ResourceId": text(resource), "Reason": "Zero observed quantity and cost; no effective rate to project.",
            })
            continue
        if not error:
            rows = price_groups.get((key.account, key.profile, key.currency, meter), empty_prices)
            if price_protection:
                rows = rows.loc[rows["PriceType"].map(lambda value: text(value).casefold() == "consumption")]
                if contract == "ea":
                    rows = rows.loc[rows["_offer"].eq(key.pricing_context)]
            observed = group.iloc[0].copy()
            observed["Quantity"] = total_quantity
            observed["CostInPricingCurrency"] = total_cost
            try:
                bands, day_factor = _bands(rows, observed, key, contract, days, price_protection)
            except ValueError as exc:
                error = str(exc)
        if error:
            pool.issues.append(f"{meter}: {error}")
            diagnostics.append({"Status": "Pool excluded", "Pool": str(key), "MeterId": meter, "ResourceId": text(resource), "Reason": error})
            continue
        demand = np.zeros(days)
        for day, quantity in daily_quantities.items():
            demand[day.day - 1] = capacity_quantity(key.eligibility.family, text(unit), float(quantity), days)
        try:
            pool.streams.append(Stream(meter, text(resource), demand, bands, day_factor))
        except ValueError as exc:
            pool.issues.append(f"{meter}: {exc}")
            diagnostics.append({"Status": "Pool excluded", "Pool": str(key), "MeterId": meter, "ResourceId": text(resource), "Reason": str(exc)})
    ri = prices.loc[prices["PriceType"].map(lambda value: text(value).casefold() == "reservedinstance")]
    offers_by_context: dict[tuple[str, str, str, Eligibility], list[Offer]] = {}
    invalid_by_context: dict[tuple[str, str, str, Eligibility, str], set[int]] = {}
    for _, row in ri.iterrows():
        region = text(row["_region"])
        if region not in PRICE_INCREASE_BY_REGION:
            continue
        try:
            shape = reservation_shape(row, region)
        except ValueError as exc:
            diagnostics.append({"Status": "Reservation catalog review", "MeterId": row["MeterId"], "Reason": str(exc)})
            # A malformed potentially applicable offer must not certify any pool optimal.
            for pool in pools.values():
                key = pool.key
                if (
                    (key.account, key.profile, key.currency) == (row["_account"], row["_profile"], row["_currency"])
                    and key.eligibility.region == region
                    and key.eligibility.family == RI_FAMILIES.get(text(row["MeterSubCategory"]).casefold())
                    and (contract != "ea" or not row["_offer"] or row["_offer"] == key.pricing_context)
                ):
                    pool.issues.append(str(exc))
            continue
        if shape is None:
            continue
        eligibility, months, capacity, label = shape
        context_key = (text(row["_account"]), text(row["_profile"]), text(row["_currency"]), eligibility)
        price = row["UnitPrice"]
        if pd.isna(price) or not math.isfinite(float(price)) or float(price) < 0:
            invalid_by_context.setdefault((*context_key, text(row["_offer"])), set()).add(months)
            diagnostics.append({"Status": "Invalid reservation price", "MeterId": row["MeterId"], "Reason": "Missing, negative or nonfinite customer UnitPrice."})
            continue
        reference = f"{text(row['ProductId'])}/{text(row['SkuId'])}/{row['MeterId']}"
        offers_by_context.setdefault(context_key, []).append(
            Offer(eligibility, months, capacity, label, float(price), (reference,), text(row["_offer"])),
        )
    for pool in pools.values():
        key = pool.key
        lookup = (key.account, key.profile, key.currency, key.eligibility)
        applicable = [
            offer for offer in offers_by_context.get(lookup, [])
            if contract != "ea" or not offer.offer_id or offer.offer_id == key.pricing_context
        ]
        alternatives: dict[tuple[int, float], list[Offer]] = {}
        for offer in applicable:
            alternatives.setdefault((offer.months, offer.capacity), []).append(offer)
        for (months, capacity), same_shape in alternatives.items():
            distinct = {round(offer.total_price, 8) for offer in same_shape}
            if len(distinct) > 1:
                pool.incomplete_terms.add(months)
                diagnostics.append({
                    "Status": "Conflicting reservation prices", "Pool": str(key),
                    "Reason": f"{months} months / {capacity:g} GiB: customer prices {sorted(distinct)}; excluded from optimal-term certification.",
                })
                continue
            first = same_shape[0]
            pool.offers.append(Offer(
                first.eligibility, months, capacity, first.label, first.total_price,
                tuple(sorted({ref for offer in same_shape for ref in offer.references})), first.offer_id,
            ))
        pool.incomplete_terms.update(invalid_by_context.get((*lookup, ""), set()))
        if contract == "ea":
            pool.incomplete_terms.update(invalid_by_context.get((*lookup, key.pricing_context), set()))
        if not pool.offers:
            diagnostics.append({"Status": "No reservation prices", "Pool": str(key), "Reason": "No supported customer RI offer; no public-price fallback."})
    if not pools:
        diagnostics.append({
            "Status": "No eligible reservable demand",
            "Reason": "No eligible demand remains after excluding unmapped subscriptions."
            if unmapped_subscriptions else "No affected-region supported base-capacity OnDemand Usage found.",
        })
    inputs: dict[str, object] = {
        "Usage details": usage_path, "Pricesheet": pricesheet_path, "Contract": contract.upper(),
        "Reference month": month.strftime("%Y-%m"), "Reference days": days,
        "Scope": scope, "Purchase date": purchase_date.isoformat(), "Price protection": price_protection,
        "Selected subscriptions": "; ".join(subscriptions) if subscriptions is not None else "All in export",
        "Eligible usage rows": len(relevant),
        "Excluded unmapped subscriptions": unmapped_subscriptions,
        "Excluded unmapped usage rows": unmapped_rows,
        "Pools": len(pools), "Source reservation price rows": len(ri),
        "Usage export completeness": "Full export assumed; month bounds and all calendar days checked. Missing resources/parts cannot be inferred.",
        "Price basis": "PAYG: observed usage CostInPricingCurrency / Quantity (EA Cost in BillingCurrency). RI: customer pricesheet UnitPrice.",
        "Fixed effective PAYG rate": "Month-weighted sum(cost) / sum(quantity), per subscription/resource/meter/unit and billing context; held fixed for all remaining PAYG, including the post-RI-expiry tail.",
        "Usage adjustments": "Signed ledger adjustments netted per stream/day for capacity and across the month for cost. Missing/nonfinite inputs, negative net daily capacity or monthly cost, and nonzero cost with zero net monthly quantity require review.",
        "Volume-tier simplification": "No re-tiering as RI purchases reduce PAYG volume. Lost volume discounts could increase actual PAYG effective rates and reduce realized savings; interactions between adopted recommendations are not modeled.",
        "RI amount basis": "Source RI UnitPrice is the full-term total; divided by actual term months, not the source monthly/hourly label.",
        "PAYG allocation": "Highest-priced residual streams retained, conservative only within the fixed observed-rate assumption; no assumed Azure coverage priority.",
        "Time approximation": "Daily capacity, uniform within each day; zero-demand days retained. GB/TB storage labels interpreted as binary.",
        "Projection": "Reference month repeated unchanged; static Before/After regimes, no renewal, no growth, no discounting.",
        "Reservation purchase": "New coverage of OnDemand Usage only; existing RI inventory/expiry not modeled.",
        "Increase effective date": "2027-02-01; reference RI prices held unchanged in both scenarios.",
        "Business entity scope": "Financial grouping only; not necessarily an enforceable native Azure reservation scope.",
    }
    return Prepared(
        list(pools.values()), diagnostics, inputs, month,
        usage_metadata=metadata, pricesheet_metadata=price_metadata,
    )


def _bands(
    rows: pd.DataFrame, usage_row: pd.Series, key: PoolKey, contract: Contract,
    days: int, protection: bool,
) -> tuple[tuple[Band, ...], float]:
    price, factor = normalize_rate(
        key.eligibility.family, text(usage_row["UnitOfMeasure"]),
        float(usage_row["CostInPricingCurrency"]) / float(usage_row["Quantity"]), days,
    )
    cap: float | None = None
    if protection:
        if rows.empty:
            raise ValueError("No matching consumption BasePrice / OfferId for price protection.")
        for _, row in rows.iterrows():
            attributes = consumption(
                text(row["MeterCategory"]), text(row["MeterSubCategory"]), text(row["MeterName"]),
                text(row["UnitOfMeasure"]), text(row["_region"]),
            )
            if attributes.eligibility != key.eligibility:
                raise ValueError("Consumption meter attributes do not match usage eligibility for price protection.")
        selected = add_base_prices_in_usage_unit(
            pd.DataFrame([usage_row]), rows, contract,
            policy=BasePricePolicy.CURRENT_USAGE_PROTECTION, context="Storage reservations",
        ).iloc[0]
        if selected["_BasePriceSelectionStatus"] != "Available" or pd.isna(selected["BasePriceInUsageUnitPAYG"]):
            raise ValueError(f"Price-protection BasePrice unavailable: {selected['_BasePriceSelectionStatus']}")
        cap, _ = normalize_rate(
            key.eligibility.family, text(usage_row["UnitOfMeasure"]),
            float(selected["BasePriceInUsageUnitPAYG"]), days,
        )
    increase = 1 + PRICE_INCREASE_BY_REGION[key.eligibility.region] / 100
    after = price * increase if cap is None else min(price * increase, cap)
    return (Band(0, price, after),), factor
