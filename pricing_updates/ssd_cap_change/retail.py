"""Standard SSD transaction meter discovery, customer prices, and cost estimates."""

from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Iterable, Iterator, Mapping
from urllib.parse import urlsplit
from uuid import UUID

import pandas as pd
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from core._sources_common import ColumnFilter
from core.pricesheet import (
    PricesheetMetadata, expand_included_quantity_to_tier_rows,
    get_contract_type, load_pricesheet,
)
from core.units_of_measure import get_quantity, get_unit_price
from pricing_updates.ssd_cap_change.impact import (
    Assessment, Disk, disk_configurations, get_redundancy,
)
from pricing_updates.ssd_cap_change.recommendations import (
    DiskPrice, Family, PriceBand, PriceBook, PriceKey, PriceProblem,
    RecommendationError, finite_number,
)


logger = logging.getLogger(__name__)
RETAIL_URL = "https://prices.azure.com/api/retail/prices"
RETAIL_FILTER = (
    "productName eq 'Standard SSD Managed Disks' "
    "and (meterName eq 'E4 LRS Disk Operations' or meterName eq 'E4 ZRS Disk Operations') "
    "and priceType eq 'Consumption'"
)
# E4 is a representative transaction SKU, not the assessed disk's capacity tier.
TRANSACTION_SKUS = {"E4 LRS": "LRS", "E4 ZRS": "ZRS"}


def normalize_currency(value: str) -> str:
    currency = value.strip().upper()
    if re.fullmatch(r"[A-Z]{3}", currency) is None:
        raise ValueError("Retail currency must be a three-letter code, for example USD or EUR")
    return currency


def normalize_discount(value: float) -> float:
    if (
        isinstance(value, bool) or not isinstance(value, (int, float))
        or not math.isfinite(value) or not 0 <= value <= 100
    ):
        raise ValueError("Discount must be a finite percentage between 0 and 100")
    return float(value)


@dataclass(frozen=True)
class TransactionPrice:
    region: str
    redundancy: str
    meter_id: str
    currency: str
    unit_of_measure: str
    unit_price: float
    price_per_operation: float
    effective_start: datetime
    warning: str = ""
    public_fallback: bool = False

    @property
    def meter_name(self) -> str:
        return f"E4 {self.redundancy} Disk Operations"

    def cost(self, operations: float | None) -> float | None:
        if operations is None:
            return None
        value = operations * self.price_per_operation
        if not math.isfinite(value):
            raise ValueError(f"Transaction cost overflowed for retail meter {self.meter_id}")
        return value


def _text(item: dict[str, object], field: str) -> str:
    value = item.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Retail price record has missing or invalid {field}")
    return value.strip()


def _parse_price(item: dict[str, object], currency: str) -> TransactionPrice:
    if (
        item.get("productName") != "Standard SSD Managed Disks"
        or item.get("type") != "Consumption"
    ):
        raise ValueError("Retail API returned an unexpected transaction record")
    if item.get("currencyCode") != currency:
        raise ValueError(f"Retail API did not return the requested currency {currency}")
    sku = _text(item, "skuName")
    if sku not in TRANSACTION_SKUS or item.get("meterName") != f"{sku} Disk Operations":
        raise ValueError(f"Unexpected retail transaction SKU: {sku!r}")
    price = item.get("retailPrice")
    if (
        isinstance(price, bool) or not isinstance(price, (int, float))
        or not math.isfinite(price) or price < 0
    ):
        raise ValueError(f"Invalid retail price: {price!r}")
    unit = _text(item, "unitOfMeasure")
    units = get_quantity(unit, 1.0, "1")
    if not math.isfinite(units) or units <= 0:
        raise ValueError(f"Invalid transaction unit of measure: {unit!r}")
    normalized = get_unit_price(unit, float(price), "1")
    if not math.isfinite(normalized):
        raise ValueError(f"Invalid normalized retail price for {unit!r}")
    effective = datetime.fromisoformat(_text(item, "effectiveStartDate").replace("Z", "+00:00"))
    if effective.tzinfo is None or effective.utcoffset() is None:
        raise ValueError("Retail effectiveStartDate must include a UTC offset")
    return TransactionPrice(
        region=_text(item, "armRegionName").lower(), redundancy=TRANSACTION_SKUS[sku],
        meter_id=str(UUID(_text(item, "meterId"))), currency=currency,
        unit_of_measure=unit, unit_price=float(price), price_per_operation=normalized,
        effective_start=effective.astimezone(timezone.utc),
    )


def _retail_items(filter_expression: str, currency: str) -> Iterator[dict[str, object]]:
    params: dict[str, str] | None = {
        "api-version": "2023-01-01-preview", "currencyCode": f"'{currency}'",
        "$filter": filter_expression,
    }
    visited: set[str] = set()
    url = RETAIL_URL
    with requests.Session() as session:
        session.mount("https://", HTTPAdapter(max_retries=Retry(
            total=4, connect=4, read=4, status=4, backoff_factor=1,
            status_forcelist=(408, 429, 500, 502, 503, 504),
            allowed_methods=frozenset({"GET"}), respect_retry_after_header=True,
        )))
        while url:
            parsed = urlsplit(url)
            if (
                parsed.scheme != "https" or parsed.hostname != "prices.azure.com"
                or parsed.port not in (None, 443)
                or parsed.path.rstrip("/") != "/api/retail/prices"
                or parsed.username is not None or parsed.password is not None
            ):
                raise ValueError(f"Unexpected retail pagination URL: {url!r}")
            if url in visited:
                raise ValueError("Retail API returned a pagination cycle")
            visited.add(url)
            response = session.get(url, params=params, timeout=(10, 60))
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict) or not isinstance(payload.get("Items"), list):
                raise ValueError("Retail API response has no Items list")
            for item in payload["Items"]:
                if not isinstance(item, dict):
                    raise ValueError("Retail API returned an invalid price record")
                yield item
            next_url = payload.get("NextPageLink")
            if next_url is not None and not isinstance(next_url, str):
                raise ValueError("Retail API returned an invalid NextPageLink")
            url = next_url or ""
            params = None


def load_transaction_prices(
    currency: str = "USD", *, now: datetime | None = None,
) -> dict[tuple[str, str], TransactionPrice]:
    currency = normalize_currency(currency)
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None or current.utcoffset() is None:
        raise ValueError("Retail lookup time must include a UTC offset")
    prices: dict[tuple[str, str], TransactionPrice] = {}
    future = 0
    for item in _retail_items(RETAIL_FILTER, currency):
        price = _parse_price(item, currency)
        if price.effective_start > current:
            future += 1
            continue
        key = (price.region, price.redundancy)
        previous = prices.get(key)
        if previous is None or price.effective_start > previous.effective_start:
            prices[key] = price
        elif price.effective_start == previous.effective_start and price != previous:
            raise ValueError(f"Conflicting retail transaction prices for {key}")
    if not prices:
        raise ValueError(f"No current Standard SSD transaction prices returned for {currency}")
    if future:
        logger.info("Ignored %d future-dated retail transaction records", future)
    logger.info(
        "Loaded %d regional transaction prices in %s across %d region(s)",
        len(prices), currency, len({region for region, _ in prices}),
    )
    return prices


def apply_discount(
    prices: Mapping[tuple[str, str], TransactionPrice], discount: float,
) -> dict[tuple[str, str], TransactionPrice]:
    discount = normalize_discount(discount)
    factor = 1 - discount / 100
    logger.info("Applying %g%% discount to public transaction prices", discount)
    return {
        key: replace(
            price, unit_price=price.unit_price * factor,
            price_per_operation=price.price_per_operation * factor,
        )
        for key, price in prices.items()
    }


def load_pricesheet_source(
    path: str, public_prices: Mapping[tuple[str, str], TransactionPrice],
    *, include_components: bool = False, cache_dir: str | None = None,
) -> tuple[pd.DataFrame, PricesheetMetadata]:
    meter_ids = tuple(sorted({price.meter_id.lower() for price in public_prices.values()}))
    if include_components:
        contract = get_contract_type(path)
        columns = _component_pricesheet_columns(contract)
        sheet, metadata = load_pricesheet(
            path=path,
            contract_type=contract, cache_path_directory=cache_dir, return_metadata=True,
        )
        currency_column = "CurrencyCode" if contract == "ea" else "Currency"
        if missing := {"MeterId", currency_column} - set(sheet.columns):
            raise ValueError(f"Pricesheet is missing required columns: {', '.join(sorted(missing))}")
        currencies = sheet[currency_column].astype("string").str.strip().str.upper()
        # Preserve full-sheet currency evidence even when no transaction meter matches.
        sheet.attrs["UnitPriceCurrencies"] = tuple(sorted(set(currencies.dropna()) - {""}))
        selected = sheet["MeterId"].astype("string").str.strip().str.lower().isin(meter_ids)
        if {"MeterSubCategory", "PriceType"}.issubset(sheet.columns):
            selected |= sheet["MeterSubCategory"].isin(DISK_PRODUCTS) & sheet["PriceType"].eq("Consumption")
        return sheet.loc[selected, sheet.columns.intersection(columns)].drop_duplicates().copy(), metadata
    return load_pricesheet(
        path=path, filters={"MeterId": ColumnFilter(meter_ids, op="iin")},
        cache_path_directory=cache_dir, return_metadata=True,
    )


def load_pricesheet_prices(
    path: str, public_prices: Mapping[tuple[str, str], TransactionPrice],
    *, required_meter_ids: Iterable[str] | None = None,
    source: tuple[pd.DataFrame, PricesheetMetadata] | None = None,
    cache_dir: str | None = None,
) -> tuple[dict[tuple[str, str], TransactionPrice], str]:
    """Override discovered meters; fetch fallback rates in the sheet's currency."""
    meter_ids = tuple(sorted({price.meter_id.lower() for price in public_prices.values()}))
    if not meter_ids:
        raise ValueError("Retail meter discovery returned no meters for pricesheet lookup")
    required = (
        set(meter_ids) if required_meter_ids is None
        else {meter_id.strip().lower() for meter_id in required_meter_ids}
    )
    if unknown := required - set(meter_ids):
        raise ValueError(f"Unknown retail transaction meter IDs: {', '.join(sorted(unknown))}")
    sheet = source[0] if source is not None else load_pricesheet(
        path=path, filters={"MeterId": ColumnFilter(meter_ids, op="iin")},
        cache_path_directory=cache_dir,
    )
    canonical = {
        name.lower(): name for name in (
            "MeterId", "UnitPrice", "UnitOfMeasure", "CurrencyCode", "BillingCurrency", "Currency",
        )
    }
    sheet = sheet.rename(columns={
        column: canonical.get(column.lower(), column) for column in sheet.columns
    })
    if not sheet.columns.is_unique:
        raise ValueError("Pricesheet contains ambiguous duplicate column names")
    required_columns = {"MeterId", "UnitPrice", "UnitOfMeasure"}
    if missing := required_columns - set(sheet.columns):
        raise ValueError(f"Pricesheet is missing required columns: {', '.join(sorted(missing))}")
    sheet = sheet.copy()
    sheet["MeterId"] = sheet["MeterId"].astype("string").str.strip().str.lower()
    sheet = sheet.loc[sheet["MeterId"].isin(meter_ids)]
    currency_column = next(
        (column for column in ("CurrencyCode", "Currency") if column in sheet),
        None,
    )
    if currency_column is None:
        raise ValueError(
            "Pricesheet must provide UnitPrice currency: CurrencyCode (EA) or Currency (MCA). "
            "BillingCurrency alone identifies charges, not the denomination of UnitPrice."
        )
    currencies = sheet[currency_column].astype("string").str.strip().str.upper()
    if currencies.dropna().eq("").all():
        if source is not None and "UnitPriceCurrencies" in source[0].attrs:
            currencies = pd.Series(source[0].attrs["UnitPriceCurrencies"], dtype="string")
        else:
            currency_sheet = load_pricesheet(
                path=path, columns=[currency_column], cache_path_directory=cache_dir,
            )
            currencies = currency_sheet[currency_column].astype("string").str.strip().str.upper()
    distinct_currencies = sorted(set(currencies.dropna()) - {""})
    if len(distinct_currencies) != 1:
        raise ValueError(
            "Pricesheet must contain one unambiguous currency; found "
            f"{distinct_currencies or 'no currency values'}"
        )
    currency = normalize_currency(distinct_currencies[0])
    public_prices = {
        key: price for key, price in public_prices.items() if price.meter_id.lower() in required
    }
    rates: dict[str, tuple[float, str, float]] = {}
    warnings: dict[str, str] = {}
    for meter_id in sorted(required):
        group = sheet.loc[sheet["MeterId"] == meter_id]
        candidates: list[tuple[float, str, float]] = []
        missing_rows = 0
        for record in group.to_dict("records"):
            value, unit = record["UnitPrice"], record["UnitOfMeasure"]
            if (
                pd.isna(value) or (isinstance(value, str) and not value.strip())
                or pd.isna(unit) or (isinstance(unit, str) and not unit.strip())
                or pd.isna(record[currency_column]) or not str(record[currency_column]).strip()
            ):
                missing_rows += 1
                continue
            if isinstance(value, bool):
                raise ValueError(f"Invalid pricesheet UnitPrice for meter {meter_id}: {value!r}")
            try:
                amount = float(value)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"Invalid pricesheet UnitPrice for meter {meter_id}: {value!r}"
                ) from exc
            if not math.isfinite(amount) or amount < 0:
                raise ValueError(f"Invalid pricesheet UnitPrice for meter {meter_id}: {value!r}")
            if not isinstance(unit, str):
                raise ValueError(f"Invalid pricesheet UnitOfMeasure for meter {meter_id}: {unit!r}")
            units = get_quantity(unit.strip(), 1.0, "1")
            if not math.isfinite(units) or units <= 0:
                raise ValueError(f"Invalid pricesheet UnitOfMeasure for meter {meter_id}: {unit!r}")
            normalized = get_unit_price(unit.strip(), amount, "1")
            if not math.isfinite(normalized) or normalized < 0:
                raise ValueError(f"Invalid normalized pricesheet price for meter {meter_id}")
            candidates.append((normalized, unit.strip(), amount))
        messages = []
        if missing_rows:
            messages.append(
                f"Pricesheet meter {meter_id}: {missing_rows} row(s) missing UnitPrice"
                ", UnitOfMeasure, or price currency ignored."
            )
        if candidates:
            chosen = max(candidates)
            rates[meter_id] = chosen
            if len({candidate[0] for candidate in candidates}) > 1:
                messages.append(
                    f"Multiple pricesheet prices for meter {meter_id}; highest normalized "
                    f"price selected: {chosen[0]:g} {currency} per operation."
                )
        else:
            messages.append(
                f"Missing pricesheet price for meter {meter_id}; falling back to "
                f"public retail price in {currency}."
            )
        warnings[meter_id] = " ".join(messages)
    fallback_prices = public_prices
    if required - rates.keys() and any(
        price.currency != currency for price in public_prices.values()
        if price.meter_id.lower() not in rates
    ):
        logger.info(
            "Selected inventory needs pricesheet fallback; loading public prices in %s",
            currency,
        )
        fallback_prices = load_transaction_prices(currency)
    result = {}
    for key, price in public_prices.items():
        meter_id = price.meter_id.lower()
        if meter_id in rates:
            normalized, unit, amount = rates[meter_id]
            price = replace(
                price, currency=currency,
                unit_of_measure=unit, unit_price=amount, price_per_operation=normalized,
            )
        else:
            fallback = fallback_prices.get(key)
            if (
                fallback is None or fallback.currency != currency
                or fallback.meter_id.lower() != meter_id
            ):
                raise ValueError(
                    f"Missing matching public fallback for {meter_id} in {currency}: {key}"
                )
            price = fallback
        result[key] = replace(
            price, warning=" ".join(message for message in (price.warning, warnings[meter_id]) if message),
            public_fallback=meter_id not in rates,
        )
    logger.info("Applied pricesheet prices for %d transaction meter(s) in %s", len(rates), currency)
    return result, currency


def pricing_keys_for_disk(disk: Disk) -> tuple[tuple[str, str], ...]:
    configurations = disk_configurations(disk) if disk.history else ()
    redundancies = (
        sorted({red for _, red in configurations}) if configurations
        else [get_redundancy(disk.sku)]
    )
    return tuple((disk.location.strip().lower(), red) for red in redundancies)


def prices_for_disks(
    disks: Iterable[Disk], prices: Mapping[tuple[str, str], TransactionPrice], currency: str,
) -> dict[str, dict[str, TransactionPrice]]:
    """Resolve each disk's required rates by redundancy before assessment starts."""
    selected: dict[str, dict[str, TransactionPrice]] = {}
    used: dict[str, TransactionPrice] = {}
    missing: set[tuple[str, str]] = set()
    for disk in disks:
        for key in pricing_keys_for_disk(disk):
            price = prices.get(key)
            if price is None:
                missing.add(key)
            elif price.currency != currency:
                raise ValueError(f"Retail price currency mismatch for {key}: expected {currency}")
            else:
                selected.setdefault(disk.resource_id.lower(), {})[key[1]] = price
                used[price.meter_id.lower()] = price
    if missing:
        raise ValueError(
            "Missing Standard SSD retail transaction prices for: "
            + ", ".join(f"{region}/{redundancy}" for region, redundancy in sorted(missing))
        )
    warnings = {
        price.meter_id.lower(): price.warning for price in used.values() if price.warning
    }
    for warning in warnings.values():
        logger.warning("%s", warning)
    return selected


def price_assessment(
    result: Assessment, prices: Mapping[str, TransactionPrice],
) -> Assessment:
    """Apply resolved disk rates; component-free results retain the first meter."""
    if not prices:
        raise ValueError("Assessment requires at least one transaction price")
    price = next(iter(prices.values()))
    if result.components:
        missing = {component.redundancy for component in result.components} - prices.keys()
        if missing:
            raise ValueError(
                "Missing historical component prices for: " + ", ".join(sorted(missing))
            )
        rates = [prices[component.redundancy] for component in result.components]
        if any(
            rate.redundancy != component.redundancy or rate.currency != price.currency
            for rate, component in zip(rates, result.components)
        ):
            raise ValueError("Historical component prices must match redundancy and currency")
        before = math.fsum(
            rate.cost(component.before) for rate, component in zip(rates, result.components)
        )
        after = math.fsum(
            rate.cost(component.after) for rate, component in zip(rates, result.components)
        )
        return replace(
            result, meter_id=", ".join(sorted({rate.meter_id for rate in rates})),
            estimated_cost_before=before, estimated_cost_after=after,
            cost_difference=after - before,
            warning=" ".join(dict.fromkeys(
                message for message in (result.warning, *(rate.warning for rate in rates)) if message
            )),
        )


    return replace(
        result, meter_id=price.meter_id,
        estimated_cost_before=price.cost(result.billable_before),
        estimated_cost_after=price.cost(result.billable_after),
        cost_difference=price.cost(result.additional),
        warning=" ".join(message for message in (result.warning, price.warning) if message),
    )


DISK_PRODUCTS: dict[str, Family] = {
    "Standard SSD Managed Disks": "Standard",
    "Premium SSD Managed Disks": "v1",
    "Azure Premium SSD v2": "v2",
}
V2_METERS = {
    "Premium LRS Provisioned Capacity": "capacity",
    "Premium LRS Provisioned IOPS": "iops",
    "Premium LRS Provisioned Throughput (MBps)": "throughput",
}
CAPACITY_METER = re.compile(r"^([EP]\d+) (LRS|ZRS) Disks?$")


def _component_key(item: dict[str, object]) -> PriceKey | None:
    family = DISK_PRODUCTS.get(str(item.get("productName")))
    name = str(item.get("meterName"))
    region = _text(item, "armRegionName").lower()
    if family == "v2" and name in V2_METERS:
        return region, family, "LRS", V2_METERS[name]
    match = CAPACITY_METER.fullmatch(name)
    if match is None or family not in ("Standard", "v1"):
        return None
    tier, redundancy = match.groups()
    if (family == "Standard" and tier.startswith("E")) or (family == "v1" and tier.startswith("P")):
        return region, family, redundancy, tier
    return None


def _normalized_schedule(
    key: PriceKey, meter_id: str, records: list[dict[str, object]],
    currency: str, source: str, *, discount: float | None = None,
) -> DiskPrice:
    unit = "1/Month" if key[1] != "v2" else (
        "1 GiB/Hour" if key[3] == "capacity" else "1/Hour"
    )
    bands: dict[float, float] = {}
    original_units = set()
    starts, ends = set(), set()
    for record in records:
        raw_unit = record.get("UnitOfMeasure")
        price, threshold = record.get("UnitPrice"), record.get("TierMinimumUnits")
        if not isinstance(raw_unit, str) or not raw_unit.strip():
            raise RecommendationError("InvalidPriceUnit", "Missing component unit.", meter_id)
        cadence = r"/\s*Months?\s*$" if key[1] != "v2" else r"/\s*Hours?\s*$"
        if re.search(cadence, raw_unit, re.IGNORECASE) is None:
            raise RecommendationError(
                "InvalidPriceUnit", "Unsupported billing cadence; do not convert months using the unit helper's 720-hour month.",
                meter_id,
            )
        if not finite_number(price) or not finite_number(threshold):
            raise RecommendationError("InvalidPrice", "Missing/nonfinite/negative price or threshold.", meter_id)
        if not isinstance(price, (int, float)) or not isinstance(threshold, (int, float)):
            raise RecommendationError("InvalidPrice", "Component prices and thresholds must be numeric.", meter_id)
        try:
            if not finite_number(get_quantity(raw_unit, 1, unit), positive=True):
                raise ValueError("Component unit pack must be positive.")
            minimum = get_quantity(raw_unit, threshold, unit)
            rate = get_unit_price(raw_unit, price, unit)
        except ValueError as exc:
            raise RecommendationError("InvalidPriceUnit", str(exc), meter_id) from exc
        if not finite_number(rate) or not finite_number(minimum):
            raise RecommendationError("InvalidPrice", "Normalized price/threshold is invalid.", meter_id)
        included = {"iops": 3000, "throughput": 125}.get(key[3])
        if included is not None and math.isclose(minimum, included, rel_tol=0, abs_tol=1e-9):
            minimum = float(included)
        rate *= 1 - (discount or 0) / 100
        if minimum in bands and bands[minimum] != rate:
            raise RecommendationError("ConflictingPrice", "Conflicting applicable normalized UnitPrice bands.", meter_id)
        bands[minimum] = rate
        original_units.add(raw_unit)
        for field, values in (("EffectiveStartDate", starts), ("EffectiveEndDate", ends)):
            value = record.get(field)
            if value is not None and not pd.isna(value):
                values.add(str(value))
    return DiskPrice(
        key, meter_id, currency, unit,
        tuple(PriceBand(minimum, rate) for minimum, rate in sorted(bands.items())),
        source, "; ".join(sorted(starts)), "; ".join(sorted(ends)),
        "; ".join(sorted(original_units)), discount,
    )


def load_component_prices(
    regions: Iterable[str], currency: str, *, discount: float | None = None,
    now: datetime | None = None,
) -> PriceBook:
    """Adapt the reference project's v1/v2 catalogs using the shared Retail pager."""
    currency = normalize_currency(currency)
    if discount is not None:
        discount = normalize_discount(discount)
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None or current.utcoffset() is None:
        raise ValueError("Retail lookup time must include a UTC offset")
    selected_regions = sorted(set(region.strip().lower() for region in regions))
    if any(not re.fullmatch(r"[a-z0-9]+", region) for region in selected_regions):
        raise ValueError("Component lookup requires ARM region identifiers.")
    book = PriceBook(currency)
    products = " or ".join(f"productName eq '{name}'" for name in DISK_PRODUCTS)
    groups: dict[PriceKey, list[dict[str, object]]] = {}
    effective: dict[PriceKey, datetime] = {}
    for offset in range(0, len(selected_regions), 10):
        region_filter = " or ".join(
            f"armRegionName eq '{region}'" for region in selected_regions[offset:offset + 10]
        )
        expression = (
            f"serviceName eq 'Storage' and priceType eq 'Consumption' "
            f"and ({products}) and ({region_filter})"
        )
        for item in _retail_items(expression, currency):
            if item.get("isPrimaryMeterRegion") is False:
                continue
            key = _component_key(item)
            if key is None:
                continue
            if item.get("type") != "Consumption" or item.get("currencyCode") != currency:
                raise ValueError("Unexpected component price type/currency.")
            if key[0] not in selected_regions:
                raise ValueError("Retail returned an unrequested component region.")
            start = datetime.fromisoformat(_text(item, "effectiveStartDate").replace("Z", "+00:00"))
            if start.tzinfo is None or start.utcoffset() is None:
                raise ValueError("Retail component effective date must include a UTC offset.")
            if start > current or (key in effective and start < effective[key]):
                continue
            if key not in effective or start > effective[key]:
                groups[key] = []
                effective[key] = start
            groups[key].append(item)
    for key, items in groups.items():
        meter_ids = {str(UUID(_text(item, "meterId"))) for item in items}
        if len(meter_ids) != 1:
            book.problems[key] = PriceProblem("ConflictingPrice", f"Conflicting component meters for {key}.")
            continue
        meter_id = next(iter(meter_ids))
        records = [{
            "UnitOfMeasure": item.get("unitOfMeasure"),
            "UnitPrice": item.get("retailPrice"),
            "TierMinimumUnits": item.get("tierMinimumUnits"),
            "EffectiveStartDate": item.get("effectiveStartDate"),
        } for item in items]
        try:
            book.prices[key] = _normalized_schedule(
                key, meter_id, records, currency, "Retail", discount=discount,
            )
        except RecommendationError as exc:
            book.problems[key] = PriceProblem(exc.code, str(exc), meter_id)
    logger.info(
        "Discovered %d provisioned-price schedules and %d unusable schedules in %s",
        len(book.prices), len(book.problems), currency,
    )
    return book


def _component_pricesheet_columns(contract: str) -> list[str]:
    if contract not in ("ea", "mca"):
        raise ValueError("Recommendation pricesheet contract must be EA or MCA.")
    return [
        "MeterId", "MeterName", "MeterSubCategory", "MeterRegion", "UnitOfMeasure",
        "UnitPrice", "PriceType", "Term", "EffectiveStartDate", "EffectiveEndDate",
        *(("CurrencyCode", "IncludedQuantity") if contract == "ea" else ("Currency", "TierMinimumUnits")),
    ]


def load_customer_component_prices(
    path: str, discovered: PriceBook, *, transaction_meter_ids: Iterable[str] = (),
    source: tuple[pd.DataFrame, PricesheetMetadata] | None = None,
    cache_dir: str | None = None,
) -> tuple[PriceBook, PricesheetMetadata]:
    """Use the reference flow: shared source, EA expansion, unit packs, component index."""
    contract = source[1].contract_type if source is not None else get_contract_type(path)
    if contract is None:
        raise ValueError("Shared recommendation pricesheet has no contract type.")
    columns = _component_pricesheet_columns(contract)
    descriptors = {
        **{key: price.meter_id for key, price in discovered.prices.items()},
        **{key: problem.meter_id for key, problem in discovered.problems.items() if problem.meter_id},
    }
    ids = {meter_id.lower() for meter_id in descriptors.values()}
    ids.update(meter_id.lower() for meter_id in transaction_meter_ids)
    if source is None:
        sheet, metadata = load_pricesheet(
            path=path, columns=columns,
            filters={
                "MeterSubCategory": list(DISK_PRODUCTS), "PriceType": ["Consumption"],
                "MeterId": ColumnFilter(tuple(sorted(ids)), op="iin"),
            },
            return_metadata=True, cache_path_directory=cache_dir,
        )
    else:
        sheet, metadata = source
        if missing := set(columns) - set(sheet.columns):
            raise ValueError(f"Shared recommendation pricesheet is missing columns: {', '.join(sorted(missing))}")
        sheet = sheet.loc[
            sheet["MeterSubCategory"].isin(DISK_PRODUCTS) & sheet["PriceType"].eq("Consumption")
            & sheet["MeterId"].astype("string").str.strip().str.lower().isin(ids)
        ]
    book = PriceBook(discovered.currency, customer_only=True)
    currency_column = "CurrencyCode" if contract == "ea" else "Currency"
    currencies = sheet[currency_column].astype("string").str.strip().str.upper()
    distinct = set(currencies.dropna()) - {""}
    if distinct and distinct != {book.currency}:
        raise ValueError(f"Recommendation UnitPrice currency conflicts with assessment: {sorted(distinct)}.")
    sheet = sheet.loc[currencies.eq(book.currency).fillna(False)].copy()
    sheet["MeterId"] = sheet["MeterId"].astype("string").str.strip().str.lower()
    sheet = expand_included_quantity_to_tier_rows(sheet, contract_type=contract)
    grouped = {str(meter_id): group.to_dict("records") for meter_id, group in sheet.groupby("MeterId", sort=False)}
    for key in discovered.problems.keys() - descriptors.keys():
        book.problems[key] = discovered.problems[key]
    for key, meter_id in descriptors.items():
        records = grouped.get(meter_id.lower(), [])
        if not records:
            book.problems[key] = PriceProblem(
                "MissingCustomerRate", f"Missing customer UnitPrice schedule for {key}.", meter_id,
            )
            continue
        if any(
            value is not None and not pd.isna(value) and str(value).strip()
            for record in records for value in (record.get("Term"),)
        ):
            book.problems[key] = PriceProblem("UnsupportedOffer", "Consumption price has a nonempty commitment term.", meter_id)
            continue
        try:
            book.prices[key] = _normalized_schedule(key, meter_id, records, book.currency, "Customer")
        except RecommendationError as exc:
            book.problems[key] = PriceProblem(exc.code, str(exc), meter_id)
    logger.info(
        "Loaded %d customer provisioned-price schedules; %d excluded, with no public fallback",
        len(book.prices), len(book.problems),
    )
    return book, metadata
