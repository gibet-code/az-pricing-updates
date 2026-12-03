"""Render collected Standard SSD cap assessments without querying Azure."""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Mapping

import pandas as pd
from openpyxl import Workbook
from openpyxl.formatting.rule import CellIsRule
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter, range_boundaries
from openpyxl.worksheet.datavalidation import DataValidation
from openpyxl.worksheet.table import Table, TableStyleInfo
from openpyxl.worksheet.worksheet import Worksheet

from core.pricesheet import PricesheetMetadata
from core.usage_data import UsageMetadata
from pricing_updates.ssd_cap_change import data, recommendations
from pricing_updates.ssd_cap_change.impact import (
    EFFECTIVE_DATE,
    METRIC_NAMES,
    TIERS,
    TimeWindow,
    transactions_per_io,
)


DISK_HEADINGS = {
    "SubscriptionName": "Subscription Name",
    "BusinessEntity": "BusinessEntity",
    "SubscriptionId": "Subscription ID",
    "ResourceGroup": "Resource Group",
    "DiskName": "Disk Name",
    "DiskResourceId": "Disk Resource ID",
    "Location": "Region",
    "Sku": "SKU",
    "Redundancy": "Redundancy",
    "CapacityGiB": "Capacity GiB",
    "Tier": "E-Tier",
    "DiskState": "Disk State",
    "AttachmentId": "Attachment ID",
    "HostCaching": "Host Caching",
    "DiskRole": "Disk Role",
    "CreatedAt": "Created At UTC",
    "LastOwnershipUpdateTime": "Last Ownership Update UTC",
    "MetricsQueried": "Metrics Queried",
    "WindowStartUTC": "Window Start UTC (Inclusive)",
    "WindowEndUTC": "Window End UTC (Exclusive)",
    "OldHourlyCap": "Old Hourly Cap",
    "NewHourlyCap": "New Hourly Cap",
    "EstimatedTransactions": "Estimated Transactions (Observed Hours)",
    "EstimatedIOOperations": "Estimated I/O Operations",
    "EstimatedBillableBefore": "Estimated Billable Operations Before",
    "EstimatedBillableAfter": "Estimated Billable Operations After",
    "AdditionalBillableOperations": "Additional Billable Operations",
    "IncreaseFraction": "Billable Operations Increase %",
    "HoursAboveOldCap": "Hours Above Old Cap",
    "HoursAboveNewCap": "Hours Above New Cap",
    "MeterId": "Transaction Meter ID",
    "EstimatedCostBefore": "Estimated Transaction Cost Before",
    "EstimatedCostAfter": "Estimated Transaction Cost After",
    "CostDifference": "Estimated Transaction Cost Impact",
    "ExpectedHours": "Expected Hours",
    "ObservedHours": "Observed Paired Hours",
    "MissingHours": "Missing Hours",
    "CoverageFraction": "Hourly Coverage %",
    "Status": "Assessment Status",
    "Warning": "Warning / Error",
    "QuantitySource": "Quantity Source",
    "InventorySource": "Inventory Source",
}

_CAP_CHANGE_DATE = f"{EFFECTIVE_DATE.day} {EFFECTIVE_DATE:%B %Y}"
SAVINGS_BEFORE = f"Before cap change - {_CAP_CHANGE_DATE}"
SAVINGS_AFTER = f"After cap change - {_CAP_CHANGE_DATE}"
SAVINGS_SELECTOR = "$B$7"
RECOMMENDATION_AMOUNT_FORMAT = "#,##0.00;[Red]-#,##0.00"


QUANTITIES = (
    "EstimatedTransactions", "EstimatedBillableBefore",
    "EstimatedBillableAfter", "AdditionalBillableOperations",
)
COSTS = ("EstimatedCostBefore", "EstimatedCostAfter", "CostDifference")
SUMMARY_METRICS = (
    "Total SSD Disks", "Disks Impacted", "Estimated Cost Impact", "Disks Not Fully Assessed",
)


def build_summary(frame: pd.DataFrame) -> pd.DataFrame:
    include_entity = "BusinessEntity" in frame.columns
    groups: list[tuple[str, pd.DataFrame, dict[str, str]]] = [
        ("Overall", frame, {}),
    ]
    for keys, subset in frame.groupby(
        ["SubscriptionId", "SubscriptionName"],
        dropna=False, sort=True,
    ):
        subscription_id, subscription_name = keys
        groups.append(("Subscription", subset, {
            "Subscription ID": subscription_id,
            "Subscription Name": subscription_name,
        }))
    if include_entity:
        for entity, subset in frame.groupby("BusinessEntity", dropna=False, sort=True):
            groups.append(("Business Entity", subset, {"Business Entity": entity}))
    rows = []
    for grouping, subset, labels in groups:
        row: dict[str, object] = {
            "Grouping": grouping, "Subscription Name": "",
            **({"Business Entity": ""} if include_entity else {}),
            "Subscription ID": "", **labels,
            "Total SSD Disks": len(subset),
            "Disks Impacted": int(subset["CostDifference"].gt(0).sum()),
            "Estimated Cost Impact": subset["CostDifference"].sum(min_count=1),
            "Disks Not Fully Assessed": int(subset["Status"].ne("Complete").sum()),
        }
        rows.append(row)
    result = pd.DataFrame(rows)
    return pd.concat([
        result.loc[result["Grouping"] == grouping].sort_values(
            ["Estimated Cost Impact", "Subscription Name", "Subscription ID"],
            ascending=[False, True, True], na_position="last", kind="stable",
        )
        for grouping in ("Overall", "Subscription", "Business Entity")
    ], ignore_index=True)


def _append_text_safe(
    sheet: Worksheet, values: Iterable[object], *, row: int | None = None, column: int = 1,
) -> None:
    cleaned = [None if pd.isna(value) else value for value in values]
    if row is None:
        sheet.append([None] * (column - 1) + cleaned)
        row = sheet.max_row
    else:
        for index, value in enumerate(cleaned, column):
            sheet.cell(row, index, value)
    # Subscription names and entity labels are external text, never formulas.
    for cell in sheet[row]:
        if isinstance(cell.value, str):
            cell.data_type = "s"


def _write_table(
    sheet: Worksheet, frame: pd.DataFrame, name: str,
    *, percentages: set[str] | None = None,
    numbers: set[str] | None = None,
    amounts: set[str] | None = None,
    header_row: int = 1, column: int = 1,
) -> None:
    _append_text_safe(sheet, frame.columns, row=header_row, column=column)
    for row, values in enumerate(frame.itertuples(index=False, name=None), header_row + 1):
        _append_text_safe(sheet, values, row=row, column=column)
    for cell in sheet[header_row][column - 1:column + len(frame.columns) - 1]:
        cell.fill = PatternFill("solid", fgColor="1F4E78")
        cell.font = Font(bold=True, color="FFFFFF")
        cell.alignment = Alignment(wrap_text=True, vertical="top")
    sheet.row_dimensions[header_row].height = 45
    last_column = get_column_letter(column + len(frame.columns) - 1)
    reference = f"{get_column_letter(column)}{header_row}:{last_column}{header_row + len(frame)}"
    if len(frame):
        table = Table(displayName=name, ref=reference)
        table.tableStyleInfo = TableStyleInfo(
            name="TableStyleMedium2", showRowStripes=True,
        )
        sheet.add_table(table)
    else:
        sheet.auto_filter.ref = reference
    for index, heading in enumerate(frame.columns, column):
        width = min(45, max(18, len(heading) + 2))
        sheet.column_dimensions[get_column_letter(index)].width = width
        number_format = None
        if heading in (percentages or set()):
            number_format = "0.00%"
        elif heading in (amounts or set()):
            number_format = "#,##0.00"
        elif heading in (numbers or set()):
            number_format = "#,##0"
        for cells in sheet.iter_cols(
            min_col=index, max_col=index, min_row=header_row + 1,
            max_row=header_row + len(frame),
        ):
            for cell in cells:
                if number_format:
                    cell.number_format = number_format
                cell.alignment = Alignment(vertical="top")


def _date_text(value: object) -> str:
    return "Not available" if value is None or pd.isna(value) else pd.Timestamp(str(value)).date().isoformat()


def _source_files(files: Iterable[str] | None) -> str:
    names = [Path(path).name for path in files or ()]
    shown = "; ".join(names[:3])
    return (shown + f" (+{len(names) - 3} more)" if len(names) > 3 else shown) or "Not available"


def _write_card(
    sheet: Worksheet, title: str, entries: list[tuple[str, object]],
    *, row: int = 1, column: int = 1,
) -> int:
    sheet.cell(row, column, title).font = Font(bold=True, size=12)
    for offset, values in enumerate([("Field", "Value"), *entries], row + 1):
        for index, value in enumerate(values, column):
            cell = sheet.cell(offset, index, value)
            if isinstance(value, str):
                cell.data_type = "s"
            cell.alignment = Alignment(wrap_text=True, vertical="top")
            if offset == row + 1:
                cell.font = Font(bold=True)
        sheet.row_dimensions[offset].height = max(
            sheet.row_dimensions[offset].height or 0, 18,
            15 * (len(str(values[1])) // 50 + 1),
        )
    return row + len(entries) + 2


@dataclass(frozen=True)
class ReportContext:
    window: TimeWindow
    subscription_ids: list[str] | None = None
    tenant_ids: tuple[str, ...] = ()
    authentication: str = "Not provided"
    business_entity_method: str | None = None
    disk_limit: int | None = None
    query_inactive_disks: bool = False
    metrics_read_timeout: int = 120
    retail_currency: str = "USD"
    discount: float | None = None
    pricesheet_path: str | None = None
    usage_details_path: str | None = None
    skip_unimpacted_from_usage: bool = False
    usage_metadata: UsageMetadata | None = None
    pricesheet_metadata: PricesheetMetadata | None = None
    estimated_io_size_kib: float | None = None
    public_fallback_meters: Mapping[str, str] | None = None
    recommendations: recommendations.RecommendationReport | None = None


@dataclass(frozen=True)
class _ReportContent:
    assumptions: list[tuple[str, object]]
    usage_rows: list[tuple[str, object]]
    price_rows: list[tuple[str, object]]
    option_rows: list[tuple[str, object]]
    notes: list[str]


def _build_report_content(context: ReportContext, *, empty_inventory: bool) -> _ReportContent:
    window = context.window
    subscription_ids = context.subscription_ids
    tenant_ids = context.tenant_ids
    business_entity_method = context.business_entity_method
    disk_limit = context.disk_limit
    query_inactive_disks = context.query_inactive_disks
    metrics_read_timeout = context.metrics_read_timeout
    retail_currency = context.retail_currency
    discount = context.discount
    pricesheet_path = context.pricesheet_path
    usage_details_path = context.usage_details_path
    skip_unimpacted_from_usage = context.skip_unimpacted_from_usage
    usage_metadata = context.usage_metadata
    pricesheet_metadata = context.pricesheet_metadata
    estimated_io_size_kib = context.estimated_io_size_kib
    public_fallback_meters = context.public_fallback_meters
    if discount is not None and pricesheet_path is not None:
        raise ValueError("Discount and pricesheet cannot be combined")
    if skip_unimpacted_from_usage and usage_details_path is None:
        raise ValueError("Usage-based skipping requires usage details")
    multiplier = transactions_per_io(estimated_io_size_kib)
    fallback_meters = {
        meter_id.strip().lower(): name for meter_id, name in (public_fallback_meters or {}).items()
    }
    if fallback_meters and pricesheet_path is None:
        raise ValueError("Public-rate fallback metadata requires a customer pricesheet")
    pricing_mode = (
        "Customer pricesheet" if pricesheet_path is not None
        else f"Public retail less {discount:g}%" if discount is not None
        else "Public retail"
    )
    if fallback_meters:
        count = len(fallback_meters)
        pricing_mode += (
            f" with public rate fallback on {count} meter ID{'s' if count != 1 else ''} "
            "(see Assumptions for the list)"
        )
    entries = [
        ("Run Timestamp UTC", datetime.now(timezone.utc).isoformat()),
        ("Pricing Currency", retail_currency),
        ("Pricing Mode", pricing_mode),
        ("Discount Percentage", discount if discount is not None else "Disabled"),
        ("Pricesheet Path", pricesheet_path if pricesheet_path is not None else "Disabled"),
        ("Usage Details Path", usage_details_path if usage_details_path is not None else "Disabled"),
        ("Inventory Scope",
         "Usage details are authoritative: only disk IDs with Standard SSD usage in the requested "
         "dates; live inventory enriches those IDs without adding live-only disks."
         if usage_details_path is not None else "Current live Standard SSD inventory."),
        ("Host Caching",
         "Current VM OS/data disk attachment setting from Resource Graph, not historical. "
         "None means disabled; ReadOnly or ReadWrite means enabled. Multiple observed modes "
         "are listed for shared disks. Unknown means the attachment or its caching setting "
         "was not available, including usage-only disks. Informational only; estimates are unchanged."),
        ("Disk Role",
         "Current VM attachment role from Resource Graph: OS or Data. Unknown means no "
         "attachment was available, including unattached and usage-only disks, or observed "
         "attachment roles disagree. Not historical; does not change transaction estimates."),
        ("Skip Unimpacted From Usage", skip_unimpacted_from_usage),
        ("Retail Price Source", "Azure Retail Prices API; current Standard SSD "
         "E4 LRS/ZRS Disk Operations consumption meters, including non-primary regional "
         "records, keyed by region and LRS/ZRS independently of disk capacity"),
        ("Retail Price Normalization", "core.units_of_measure converts the returned "
         "unitOfMeasure price to a price per operation"),
        ("Transaction Cost", "Estimated billable operations * normalized price per operation. "
         "No additional hour multiplier. Summary and progress include observed partial subtotals; "
         "failed/unavailable estimates are excluded, not assumed zero."),
        ("Retail Price Reference", "https://prices.azure.com/api/retail/prices"),
        ("Authentication", context.authentication),
        ("Live Inventory Tenant IDs",
         ", ".join(sorted(set(tenant_ids))) or "Not available from live inventory"),
        ("Requested Subscriptions", ", ".join(subscription_ids) if subscription_ids
         else "All subscriptions represented by Standard SSD usage in the requested dates"
         if usage_details_path is not None
         else "All accessible subscriptions in the authenticated tenant's Resource Graph scope"),
        ("Disk Limit", disk_limit if disk_limit is not None else "Disabled"),
        ("Window Start UTC (Inclusive)", window.start.isoformat()),
        ("Window End UTC (Exclusive)", window.end.isoformat()),
        ("Start Date UTC (Inclusive)", window.start.date().isoformat()),
        ("End Date UTC (Inclusive)", (window.end - timedelta(microseconds=1)).date().isoformat()),
        ("Expected Window Hours", window.expected_hours),
        ("Announcement Effective Date", EFFECTIVE_DATE.isoformat()),
        ("Metric Names", ", ".join(METRIC_NAMES)),
        ("Metric Resource / Aggregation / Interval", "Microsoft.Compute/disks / Average / PT1H"),
        ("Metrics Collection", "Azure Monitor batch API; up to 50 disks per subscription/region batch"),
        ("Metrics Read Timeout Seconds", metrics_read_timeout),
        ("Metrics Retry Policy", "POST enabled; up to 4 retries within the SDK's 300-second "
         "operation budget, exponential backoff, and Retry-After support; connection timeout 10 seconds"),
        ("Query Inactive Disks", query_inactive_disks),
        ("Estimated I/O Size KiB",
         estimated_io_size_kib if estimated_io_size_kib is not None else "Not provided"),
        ("Transactions Per I/O", multiplier),
        ("I/O Operations Per Hour", "(average read operations/sec + average write operations/sec) * 3600"),
        ("Transactions Per Hour", f"Estimated hourly I/O operations * {multiplier} transaction(s) per I/O, "
         "then apply each hourly cap. Usage-derived billed quantities are not multiplied."),
        ("Before / After", "Sum min(estimated hourly transactions, respective hourly cap)"),
        ("Rounding", "Retain precision in calculations; round only the Excel display"),
        ("Business Entity Method", business_entity_method or "Disabled"),
        ("Assessment Status", "Complete: an estimate was produced from Monitor, usage details, "
         "or an enabled zero-activity assumption. Complete does not imply a positive impact. "
         "Partial: only part of the applicable period could be assessed. Failed: no estimate "
         "could be produced, including unsupported configurations and API/permission errors."),
        ("Summary Definitions", "Impacted disks have positive estimated transaction cost impact. "
         "Not fully assessed counts Partial and Failed disks. Partial observed subtotals are "
         "included without extrapolation; unavailable costs remain blank, not zero."),
        ("Monitor Accuracy", "Average read/write IOPS are performance counters, not invoice "
         "quantities. I/Os above 256 KiB may count as multiple billed transactions. A non-null "
         "hourly bucket does not establish that all underlying minute samples were present."),
        ("Impact Scope", "Replay both cap regimes over the same workload. Transaction charges "
         "only; excludes capacity charges and December invoice proration. The same selected "
         "unit price is used before and after the cap change."),
        ("Percentage Increase", "Blank when the before quantity is zero or unavailable."),
        ("Announcement Source", "Microsoft Standard SSD managed-disk transaction billing "
         "advisory; effective 3 December 2026"),
        ("Metric Reference", "https://learn.microsoft.com/en-us/azure/azure-monitor/reference/supported-metrics/microsoft-compute-disks-metrics"),
        ("Transaction Reference", "https://learn.microsoft.com/en-us/azure/virtual-machines/disks-types#standard-ssd-transactions"),
    ]
    usage_rows: list[tuple[str, object]] = [
        ("Currency", retail_currency),
        ("Start Date (Inclusive UTC)", window.start.date().isoformat()),
        ("End Date (Inclusive UTC)", (window.end - timedelta(microseconds=1)).date().isoformat()),
    ]
    price_rows: list[tuple[str, object]] = [
        ("Currency", retail_currency), ("Pricing Mode", pricing_mode),
    ]
    if usage_details_path is not None:
        usage_rows.extend([
            ("Contract Type", (usage_metadata.contract_type or "Not available").upper()
             if usage_metadata is not None else "Not available"),
            ("Observed Start", _date_text(usage_metadata.usage_start_date)
             if usage_metadata is not None else "Not available"),
            ("Observed End", _date_text(usage_metadata.usage_end_date)
             if usage_metadata is not None else "Not available"),
            ("Source Files", _source_files(usage_metadata.source_files)
             if usage_metadata is not None else "Not available"),
        ])
        entries.extend([
            ("Historical Transition Rule", "Use Standard SSD caps for the entire UTC day "
             "when Standard SSD and another disk type are billed that day. If multiple "
             "Standard SSD configurations are billed, choose the highest observed hourly "
             "caps for that day. This is not a worst-case bound on incremental impact."),
            ("Historical Redundancy Rule", "Capacity meters determine tier, redundancy, "
             "and corresponding transaction price. Transaction-meter redundancy labels "
             "do not override capacity configuration."),
            ("Historical Coverage", "Expected hours cover Standard SSD billing days only. "
             "Other-type-only days are excluded; unresolved capacity days remain missing. "
             "Historical empty metrics are unavailable, never assumed zero. Missing exact "
             "size, attachment, or lifecycle timestamps are not inferred from the tier. "
             "Usage-only inventory is not proof of deletion."),
            ("Usage Completeness", "Requested dates must be inside observed export dates. "
             "Observed bounds do not establish that every expected source file is present. "
             "Historical IDs still require correct-tenant authentication and Monitor access."),
            ("Quantity Source", "Monitor supplies I/O rates; raw estimated I/O operations and "
             "converted estimated transactions are reported separately."
             + (" Usage details supplies billed transaction units for disks passing the usage gate."
                if skip_unimpacted_from_usage else " All quantities are estimated from Monitor.")),
        ])
        if skip_unimpacted_from_usage:
            entries.append((
                "Usage Gate Rule", "Every established Standard SSD billing day in the requested "
                "dates must have a nonnegative transaction quantity strictly below its old "
                "hourly cap. Equality fails. Missing transaction rows on known capacity days "
                "count as zero. Negative adjustments and same-day capacity/type transitions "
                "require Monitor. Copy qualifying quantities to before and after, with zero "
                "impact; no Monitor queries or measured hourly coverage are claimed.",
            ))
    else:
        entries.extend([
            ("Current Configuration", "Assume today's disk capacity and SKU throughout the "
             "requested period. Deleted and inaccessible disks are absent from discovery."),
            ("No Metrics Rule", "A successful empty Monitor response is assumed to mean zero "
             "activity: Complete, Quantity Source = Assumed zero. API/permission failures "
             "are Failed; unpaired values are Partial with no calculated hourly total."),
            ("Quantity Source", "Monitor: I/O rates converted to estimated transactions using "
             "the selected model; estimated raw I/O operations are reported separately. Assumed zero: zero "
             "activity inferred from an empty response or an enabled inactive-state shortcut."),
        ])
        if not query_inactive_disks:
            entries.append((
                "Inactive Disk Rule", "Skip Monitor for Unattached, Reserved, or ActiveSAS disks "
                "when LastOwnershipUpdateTime is at/before the window start or empty. An empty "
                "timestamp assumes the current state persisted throughout the period. Invalid "
                "timestamps require Monitor. Status is Complete with Quantity Source = Assumed "
                "zero; measured coverage is not claimed.",
            ))
    if pricesheet_path is not None:
        price_rows.extend([
            ("Contract Type", (pricesheet_metadata.contract_type or "Not available").upper()
             if pricesheet_metadata is not None else "Not available"),
            ("Effective Start", _date_text(pricesheet_metadata.effective_start_date)
             if pricesheet_metadata is not None else "Not available"),
            ("Effective End", _date_text(pricesheet_metadata.effective_end_date)
             if pricesheet_metadata is not None else "Not available"),
            ("Source Files", _source_files(pricesheet_metadata.source_files)
             if pricesheet_metadata is not None else "Not available"),
        ])
        entries.append((
            "Pricesheet Rule", "Use customer UnitPrice normalized to a price per operation. "
            "Currency comes from EA CurrencyCode or MCA Currency, not MCA BillingCurrency. "
            "Select the highest normalized rate when prices differ. "
            "Rates are selected estimates, not reconstructed historical invoice charges.",
        ))
        if fallback_meters:
            entries.append((
                "Public Rate Fallback",
                f"Public transaction rates in the pricesheet currency ({retail_currency}) "
                f"were selected for {len(fallback_meters)} distinct meter ID(s) without usable "
                "customer rates. The meter IDs and names are listed below.",
            ))
            entries.extend(
                (f"Public Rate Fallback Meter {index}", f"{meter_id} | {name}")
                for index, (meter_id, name) in enumerate(sorted(fallback_meters.items()), start=1)
            )
    else:
        entries.append((
            "Public Pricing Rule", "Use current regional public transaction rates in the "
            "selected currency. Non-USD retail rates are budget references."
            + (f" Apply a {discount:g}% discount to public prices." if discount is not None else ""),
        ))
        if discount is not None:
            price_rows.append(("Discount Percentage", discount))
    if estimated_io_size_kib is not None:
        entries.append((
            "I/O Size Model", f"Assume every Monitor read and write I/O is {estimated_io_size_kib:g} KiB. "
            f"Use ceil(size / 256 KiB) = {multiplier} transactions per I/O before hourly caps. "
            "This representative-size scenario is not an exact conversion of an average request "
            "size: the actual size distribution is unknown. It can only maintain or increase the "
            "baseline impact. Billing-counter differences and missing metrics are not resolved. "
            "Usage-derived quantities are already billed transaction units and remain unchanged; "
            "their raw I/O operation count is unknown.",
        ))
    else:
        entries.append((
            "I/O Count Model", "Assume one transaction per Monitor I/O operation before hourly caps. "
            "No I/O size or request-size distribution is inferred.",
        ))
    if disk_limit is not None:
        entries.append(("Limited Scope", f"At most {disk_limit} disks selected in resource ID "
                        "order after scope resolution. Totals do not represent the full inventory."))
    if business_entity_method:
        entries.append((
            "Business Entity Mapping",
            "Current organizational mapping, not historical; level 0 is the tenant root. "
            "Unknown means the subscription was not mapped, not that the mapping request failed.",
        ))
    entries.extend((f"Usage Metadata: {key}", value) for key, value in usage_rows)
    entries.extend((f"Pricing Metadata: {key}", value) for key, value in price_rows)

    option_rows: list[tuple[str, object]] = [
        ("Skip Unimpacted From Usage", skip_unimpacted_from_usage),
        ("Query Inactive Disks", query_inactive_disks),
        ("Estimated I/O Size KiB",
         estimated_io_size_kib if estimated_io_size_kib is not None else "Not provided"),
        ("Transactions Per I/O", multiplier),
        ("Disk Limit", disk_limit if disk_limit is not None else "Disabled"),
        ("Business Entity Method", business_entity_method or "Disabled"),
        ("Subscriptions", ", ".join(subscription_ids) if subscription_ids else "No explicit filter"),
    ]
    notes = [
        "Scope: only Standard SSD usage in the selected dates; live inventory enriches those IDs."
        if usage_details_path else "Scope: current live Standard SSD inventory and today's configuration.",
        "Complete describes assessment completion, not impact. Quantity Source identifies the method.",
        "Positive cost impact identifies impacted disks. Partial and Failed disks are not fully assessed. "
        "Costs include partial observed subtotals without extrapolation; unavailable costs stay blank.",
    ]
    if skip_unimpacted_from_usage:
        notes.append("Usage-based skipping is enabled; qualifying billed quantities are reused with zero impact.")
    if estimated_io_size_kib is not None:
        notes.append(
            f"Monitor size scenario: {estimated_io_size_kib:g} KiB per I/O, {multiplier} transaction(s) "
            "per I/O before caps. Billed usage quantities are unchanged; raw I/O counts stay separate."
        )
    if disk_limit is not None:
        notes.append(f"Disk limit enabled: totals cover at most {disk_limit} selected disks.")
    if empty_inventory:
        notes.append("No matching Standard SSD disks found in the selected scope.")
    if context.recommendations is not None:
        report = context.recommendations
        option_rows.append(("Premium Recommendations", "Enabled"))
        entries.extend([
            ("Premium Recommendations", "Enabled; financial candidates, not migration approval"),
            ("Recommendation Pricing Mode", "Customer only; public fallback use: zero" if report.customer_only else "Public retail"),
            ("Recommendation Period Proration", "Monthly rate * assessed hours / 730; hourly rate * assessed hours. Monthly equivalent = period amount * 730 / assessed hours."),
            ("Recommendation Cost Boundary", "Premium has no transaction charges, not unlimited performance. Paid/on-demand bursting is not enabled. Migration, snapshot and protection-transition costs are excluded."),
            ("Recommendation Collection Incomplete", report.operational_failure),
            *report.pricing_metadata,
        ])
        entries.extend(
            (f"Recommendation Prerequisite {index}", caveat)
            for index, caveat in enumerate(recommendations.CAVEATS, 1)
        )
        for price in report.used_prices:
            entries.append((
                f"Recommendation Price {price.reference}",
                f"Key={price.key}; unit={price.unit}; bands="
                + "; ".join(f"{band.minimum:g}: {band.rate:.15g}" for band in price.bands)
                + f"; effective={price.effective_start} to {price.effective_end}; "
                f"source units={price.source_units}; discount={price.discount}",
            ))
        notes.append("Optional Premium financial candidates are separate from assessment totals; see Recommendations and Recommendation Diagnostics.")
    return _ReportContent(entries, usage_rows, price_rows, option_rows, notes)


def _write_disks(sheet: Worksheet, frame: pd.DataFrame) -> None:
    sheet.freeze_panes = "A2"
    ordered = frame.sort_values("DiskResourceId", key=lambda values: values.str.lower())
    disk_frame = ordered.rename(columns=DISK_HEADINGS)
    _write_table(
        sheet, disk_frame, "StandardSSDDisks",
        percentages={
            DISK_HEADINGS["IncreaseFraction"], DISK_HEADINGS["CoverageFraction"],
        },
        numbers={
            DISK_HEADINGS[column] for column in (
                *QUANTITIES, "EstimatedIOOperations", "CapacityGiB", "OldHourlyCap", "NewHourlyCap",
                "HoursAboveOldCap", "HoursAboveNewCap", "ExpectedHours",
                "ObservedHours", "MissingHours",
            )
        },
        amounts={DISK_HEADINGS[column] for column in COSTS},
    )


def _write_summary(
    summary: Worksheet, frame: pd.DataFrame, context: ReportContext, content: _ReportContent,
) -> None:
    summary.sheet_view.zoomScale = 85
    next_row = max(
        _write_card(
            summary, "Usage Metadata" if context.usage_details_path else "Assessment Metadata",
            content.usage_rows,
        ),
        _write_card(
            summary, "Pricesheet Metadata" if context.pricesheet_path else "Pricing Metadata",
            content.price_rows, column=10,
        ),
        _write_card(summary, "Assessment Options", content.option_rows, column=13),
    )
    recommendation_frame = (
        data.build_recommendation_frame(context.recommendations, frame)
        if context.recommendations is not None else None
    )
    references: dict[str, str] = {}
    if recommendation_frame is not None:
        summary.cell(next_row + 1, 1, "Savings selection").font = Font(bold=True)
        summary.cell(next_row + 1, 2, f"='Recommendations'!{SAVINGS_SELECTOR}")
        summary.merge_cells(
            start_row=next_row + 1, start_column=3, end_row=next_row + 1, end_column=8,
        )
        link = summary.cell(
            next_row + 1, 3, "Change this on the Recommendations tab using Show Savings (B7).",
        )
        link.hyperlink = "#'Recommendations'!B7"
        link.style = "Hyperlink"
        if not recommendation_frame.empty:
            table = summary.parent["Recommendations"].tables["SSDPremiumRecommendations"]
            _, header, _, last = range_boundaries(table.ref)
            for index, heading in enumerate(recommendation_frame.columns, 1):
                letter = get_column_letter(index)
                references[heading] = f"'Recommendations'!${letter}${header + 1}:${letter}${last}"
        next_row += 2
    summary.cell(next_row + 1, 1, "Main Considerations").font = Font(bold=True, size=12)
    summary.merge_cells(start_row=next_row + 2, start_column=1,
                        end_row=next_row + 2, end_column=8)
    note = summary.cell(next_row + 2, 1, "\n".join(content.notes))
    note.alignment = Alignment(wrap_text=True, vertical="top")
    summary.row_dimensions[next_row + 2].height = 25 * len(content.notes)
    next_row += 4
    summary_frame = build_summary(frame)
    for grouping, title, name, labels in (
        ("Overall", "Overall Impact", "SSDOverallImpact", []),
        ("Business Entity", "Impact by Business Entity", "SSDBusinessEntityImpact", ["Business Entity"]),
        ("Subscription", "Impact by Subscription", "SSDSubscriptionImpact",
         ["Subscription Name", "Subscription ID"]),
    ):
        if grouping == "Business Entity" and "BusinessEntity" not in frame.columns:
            continue
        section = summary_frame.loc[
            summary_frame["Grouping"] == grouping, [*labels, *SUMMARY_METRICS]
        ].copy()
        if recommendation_frame is not None:
            counts = []
            for _, scope in section.iterrows():
                matches = recommendation_frame
                for label in labels:
                    matches = matches.loc[matches[label].eq(scope[label])]
                counts.append(len(matches) or None)
            section["Disks with Recommendation"] = counts
            section["Potential Monthly Savings"] = None
        _append_text_safe(summary, [title], row=next_row)
        summary.cell(next_row, 1).font = Font(bold=True, size=12)
        first_column = 3 - len(labels)
        _write_table(
            summary, section, name, header_row=next_row + 1, column=first_column,
            numbers={*SUMMARY_METRICS, "Disks with Recommendation"},
            amounts={"Estimated Cost Impact", "Potential Monthly Savings"},
        )
        if recommendation_frame is not None:
            for heading in ("Disks with Recommendation", "Potential Monthly Savings"):
                index = first_column + section.columns.get_loc(heading)
                summary.cell(next_row + 1, index).fill = PatternFill("solid", fgColor="548235")
            for row_number, (_, scope) in enumerate(section.iterrows(), next_row + 2):
                if pd.isna(scope["Disks with Recommendation"]):
                    continue
                amount = references[data.RECOMMENDATION_SUMMARY_COLUMNS[-1]]
                terms = [
                    f"--EXACT({references[label]},${get_column_letter(first_column + index)}{row_number})"
                    for index, label in enumerate(labels)
                ]
                formula = f"=SUMPRODUCT({','.join([*terms, amount])})" if terms else f"=SUM({amount})"
                cell = summary.cell(row_number, first_column + section.columns.get_loc("Potential Monthly Savings"))
                cell.value = formula
                cell.number_format = RECOMMENDATION_AMOUNT_FORMAT
        next_row += len(section) + 4
    for column, width in {
        "A": 34, "B": 52, **{get_column_letter(index): 15 for index in range(3, 9)},
        "I": 3, "J": 34, "K": 52, "L": 3, "M": 34, "N": 52,
    }.items():
        summary.column_dimensions[column].width = width


def _write_assumptions(assumptions: Worksheet, entries: list[tuple[str, object]]) -> None:
    assumptions.freeze_panes = "A2"
    _write_table(
        assumptions, pd.DataFrame(entries, columns=["Setting", "Value"]),
        "SSDCapAssumptions",
    )
    assumptions.column_dimensions["B"].width = 110
    assumptions.column_dimensions["A"].width = 36
    for cells in assumptions.iter_cols(min_col=2, max_col=2, min_row=2):
        for cell in cells:
            cell.alignment = Alignment(wrap_text=True, vertical="top")
            assumptions.row_dimensions[cell.row].height = max(
                30, 15 * (len(str(cell.value)) // 100 + 1),
            )
    assumptions.append([])
    _append_text_safe(assumptions, [
        "E-Tier", "Maximum GiB", "Old LRS Cap/Hour", "New LRS Cap/Hour",
        "Old ZRS Cap/Hour", "New ZRS Cap/Hour",
    ])
    for tier in TIERS:
        assumptions.append([
            tier.name, tier.max_gib, tier.old_lrs, tier.new_lrs,
            tier.old_zrs, tier.new_zrs,
        ])


def _save_workbook(workbook: Workbook, output_path: Path) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=output_path.parent, prefix=f".{output_path.stem}-",
            suffix=".xlsx", delete=False,
        ) as temporary:
            temporary_path = Path(temporary.name)
        workbook.save(temporary_path)
        os.replace(temporary_path, output_path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def _selected_savings_formula(before: str, after: str) -> str:
    return (
        f'=IF({SAVINGS_SELECTOR}="{SAVINGS_BEFORE}",{before},'
        f'IF({SAVINGS_SELECTOR}="{SAVINGS_AFTER}",{after},NA()))'
    )


def _write_recommendations(
    workbook: Workbook, report: recommendations.RecommendationReport, assessment_frame: pd.DataFrame,
) -> None:
    sheet = workbook.create_sheet("Recommendations")
    sheet.sheet_view.zoomScale = 85
    frame = data.build_recommendation_frame(report, assessment_frame)
    _write_card(sheet, "Monthly savings - Premium SSD only", [
        ("Saving - Monthly Equivalent", report.monthly_v1_saving),
        ("Currency", report.currency),
        ("Recommended disks", sum(row.v1 is not None for row in report.rows)),
    ])
    _write_card(sheet, "Monthly savings - best Premium family", [
        ("Saving - Monthly Equivalent", report.monthly_best_saving),
        ("Currency", report.currency),
        ("Recommended disks", len(report.rows)),
    ], column=4)
    for row_number in range(3, 6):
        for column in (2, 5):
            sheet.cell(row_number, column).alignment = Alignment(wrap_text=False, vertical="center")
    for coordinate in ("B5", "E5"):
        sheet[coordinate].number_format = "#,##0"
    sheet["A7"] = "Show Savings"
    sheet["A7"].font = Font(bold=True)
    sheet.merge_cells("B7:E7")
    selector = sheet[SAVINGS_SELECTOR]
    selector.value = SAVINGS_AFTER
    selector.fill = PatternFill("solid", fgColor="FFF2CC")
    selector.alignment = Alignment(wrap_text=False, vertical="center")
    validation = DataValidation(
        type="list", formula1=f'"{SAVINGS_BEFORE},{SAVINGS_AFTER}"', allow_blank=False,
        showDropDown=False, errorStyle="stop", showErrorMessage=True,
    )
    validation.errorTitle = "Invalid savings selection"
    validation.error = "Select Before or After cap change from the list."
    sheet.add_data_validation(validation)
    validation.add(selector)
    sheet.merge_cells("A8:E8")
    sheet["A8"] = "Same recommendations and counts; before-change savings may be negative."
    sheet["A8"].alignment = Alignment(wrap_text=False, vertical="center")
    workbook.calculation.fullCalcOnLoad = True
    workbook.calculation.forceFullCalc = True
    workbook.calculation.calcMode = "auto"
    prerequisites = [
        *((f"Prerequisite {index}", caveat) for index, caveat in enumerate(recommendations.CAVEATS, 1)),
        ("Period UTC", f"{report.window.start.isoformat()} to {report.window.end.isoformat()} (exclusive)"),
        ("Collection", "INCOMPLETE - see diagnostics" if report.operational_failure else "See diagnostics for exclusions and allowed-scenario warnings"),
    ]
    next_row = _write_card(
        sheet, "Financial candidates - manual validation required", prerequisites, column=7,
    )
    for row_number in range(3, 3 + len(prerequisites)):
        for column in (7, 8):
            sheet.cell(row_number, column).alignment = Alignment(wrap_text=False, vertical="center")
        sheet.row_dimensions[row_number].height = 18
    if frame.empty:
        _append_text_safe(sheet, ["No eligible disk has a fully priced Premium alternative strictly cheaper after the cap change. See Recommendation Diagnostics."], row=next_row + 1)
        next_row += 2
    group_row, header_row = next_row + 1, next_row + 2
    for family, start, end in (
        ("Configuration and savings (monthly equivalent; selected cap regime)",
         data.RECOMMENDATION_SUMMARY_COLUMNS[0], data.RECOMMENDATION_SUMMARY_COLUMNS[-1]),
        ("Premium SSD (v1)", "v1 SKU", "v1 Validation / Caveats"),
        ("Premium SSD v2", "v2 SKU", "v2 Validation / Caveats"),
    ):
        first, last = frame.columns.get_loc(start) + 1, frame.columns.get_loc(end) + 1
        sheet.merge_cells(start_row=group_row, start_column=first, end_row=group_row, end_column=last)
        sheet.cell(group_row, first, family).font = Font(bold=True, color="FFFFFF")
        sheet.cell(group_row, first).fill = PatternFill("solid", fgColor="548235" if "v2" in family else "305496")
    _write_table(sheet, frame, "SSDPremiumRecommendations", header_row=header_row)
    summary_end = frame.columns.get_loc(data.RECOMMENDATION_SUMMARY_COLUMNS[-1]) + 1
    sheet.freeze_panes = f"F{header_row + 1}"
    sheet.sheet_properties.outlinePr.summaryRight = False
    sheet.sheet_properties.outlinePr.showOutlineSymbols = True
    # openpyxl reads this limit before serializing the individual columns.
    sheet.column_dimensions.max_outline = 1
    sheet.column_dimensions[get_column_letter(summary_end)].collapsed = True
    for column in ("A", "D"):
        sheet.column_dimensions[column].width = 28
    for heading, width in zip(data.RECOMMENDATION_SUMMARY_COLUMNS, (35, 35, 15, 50, 15)):
        sheet.column_dimensions[get_column_letter(frame.columns.get_loc(heading) + 1)].width = width
    for row_number in range(header_row + 1, header_row + len(frame) + 1):
        sheet.row_dimensions[row_number].height = 18
    for index, heading in enumerate(frame.columns, 1):
        monetary = "Cost" in heading or "Saving" in heading or "Total" in heading
        if index > summary_end:
            dimension = sheet.column_dimensions[get_column_letter(index)]
            dimension.hidden = True
            dimension.outlineLevel = 1
        for cells in sheet.iter_cols(
            min_col=index, max_col=index, min_row=header_row + 1, max_row=header_row + len(frame),
        ):
            for cell in cells:
                if monetary:
                    cell.number_format = RECOMMENDATION_AMOUNT_FORMAT
                cell.alignment = Alignment(wrap_text=False, vertical="center")
                if "Saving Before" in heading and isinstance(cell.value, (int, float)) and cell.value < 0:
                    cell.fill = PatternFill("solid", fgColor="FCE4D6")
    for summary_heading, family, card in (
        ("Premium SSD Saving - Monthly Equivalent", "v1", "B3"),
        ("Best Premium Saving - Monthly Equivalent", "best", "E3"),
    ):
        column = get_column_letter(frame.columns.get_loc(summary_heading) + 1)
        for row_number, row in enumerate(report.rows, header_row + 1):
            candidate = row.v1 if family == "v1" else row.best
            if candidate is None:
                continue
            prefix = candidate.configuration.family
            before_column = get_column_letter(frame.columns.get_loc(f"{prefix} Saving Before - Monthly Equivalent") + 1)
            after_column = get_column_letter(frame.columns.get_loc(f"{prefix} Saving After - Monthly Equivalent") + 1)
            cell = sheet[f"{column}{row_number}"]
            cell.value = _selected_savings_formula(
                f"{before_column}{row_number}", f"{after_column}{row_number}",
            )
        if report.rows:
            cell_range = f"{column}{header_row + 1}:{column}{header_row + len(frame)}"
            sheet[card] = f"=SUM({cell_range})"
            sheet.conditional_formatting.add(cell_range, CellIsRule(
                operator="lessThan", formula=["0"], fill=PatternFill("solid", fgColor="FCE4D6"),
            ))
        sheet[card].number_format = RECOMMENDATION_AMOUNT_FORMAT
        sheet.conditional_formatting.add(card, CellIsRule(
            operator="lessThan", formula=["0"], fill=PatternFill("solid", fgColor="FCE4D6"),
        ))
    diagnostics = workbook.create_sheet("Recommendation Diagnostics")
    diagnostic_frame = data.build_recommendation_diagnostics(report)
    counts = diagnostic_frame.groupby(["Outcome", "Family", "ReasonCode"], sort=True).size().reset_index(name="Count")
    _write_table(diagnostics, counts, "SSDPremiumDiagnosticCounts", numbers={"Count"})
    detail_row = len(counts) + 4
    _write_table(diagnostics, diagnostic_frame, "SSDPremiumDiagnosticDetails", header_row=detail_row)
    diagnostics.freeze_panes = f"B{detail_row + 1}"
    diagnostics.column_dimensions["E"].width = 100
    for cells in diagnostics.iter_cols(min_col=5, max_col=5, min_row=detail_row + 1):
        for cell in cells:
            cell.alignment = Alignment(wrap_text=True, vertical="top")


def write_workbook(frame: pd.DataFrame, output_path: Path, context: ReportContext) -> None:
    content = _build_report_content(context, empty_inventory=frame.empty)
    workbook = Workbook()
    try:
        summary = workbook.active
        if summary is None:
            raise RuntimeError("Workbook did not create its impact summary worksheet")
        summary.title = "Impact summary"
        _write_disks(workbook.create_sheet("Impact disk inventory"), frame)
        if context.recommendations is not None:
            _write_recommendations(workbook, context.recommendations, frame)
        assumptions = workbook.create_sheet("Assumptions")
        _write_summary(summary, frame, context, content)
        _write_assumptions(assumptions, content.assumptions)
        _save_workbook(workbook, output_path)
    finally:
        workbook.close()
