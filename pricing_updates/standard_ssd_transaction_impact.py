"""Estimate the Standard SSD transaction-cap change effective 3 December 2026.

Authenticate with ``az login`` or ``Connect-AzAccount`` before running. No usage export or pricesheet
is required. Both cap regimes are replayed against the same workload
(the last 30 days by default)::

    python -m pricing_updates.standard_ssd_transaction_impact --output .\\reports\\ssd.xlsx
"""

from __future__ import annotations

import argparse
import logging

from rich.console import Console
from rich.logging import RichHandler
from core.azure_auth import add_auth_arguments, create_auth_context

from pricing_updates.shared.cli import (
    BUSINESS_ENTITY_HELP, cache_directory, calendar_date as _window_date,
    nonempty_source, subscription_ids as _subscription_ids, xlsx_output,
)
from pricing_updates.ssd_cap_change import data, excel, metrics, retail, usage
from pricing_updates.ssd_cap_change.impact import (
    BUSINESS_ENTITY_METHODS, SUCCESS_STATUSES, transactions_per_io,
)


logger = logging.getLogger(__name__)


def _retail_currency(value: str) -> str:
    try:
        return retail.normalize_currency(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _discount(value: str) -> float:
    try:
        return retail.normalize_discount(float(value))
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _estimated_io_size(value: str) -> float:
    try:
        size = float(value)
        transactions_per_io(size)
        return size
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Estimate Standard SSD transaction-cap changes from Azure Monitor activity.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Use an existing Azure CLI or PowerShell sign-in. Dates select complete UTC days within 93-day Monitor retention.\n"
            "With usage details, dates must stay inside the observed export bounds.\n"
            f"{BUSINESS_ENTITY_HELP}\n\n"
            "Example:\n"
            "  python -m pricing_updates.standard_ssd_transaction_impact --output ssd.xlsx"
        ),
    )
    inputs = parser.add_argument_group("Inputs and output")
    scope = parser.add_argument_group("Scope and dates")
    pricing_options = parser.add_argument_group("Pricing and recommendations")
    collection = parser.add_argument_group("Collection and performance")
    add_auth_arguments(parser.add_argument_group("Authentication"))
    scope.add_argument(
        "--subscriptions", dest="subscription_ids", type=_subscription_ids,
        metavar="ID[,ID...]", help="Inspect selected subscription IDs; default: all accessible.",
    )
    inputs.add_argument(
        "--output", type=xlsx_output, required=True, metavar="XLSX",
        help="Excel workbook to create.",
    )
    inputs.add_argument(
        "--cache-dir", type=cache_directory, metavar="DIR",
        help="Reuse parsed local usage and pricesheets; disabled by default. Live inventory, metrics and public prices are never cached.",
    )
    collection.add_argument(
        "--max-workers", type=int, default=8,
        metavar="N",
        help="Maximum concurrent metric batches, each up to 50 disks (default: 8).",
    )
    scope.add_argument(
        "--limit", type=int, metavar="N",
        help="Assess only the first N disks in resource ID order (default: no limit).",
    )
    collection.add_argument(
        "--query-inactive-disks", action="store_true",
        help="Disable the inactive-state zero shortcut. The explicit usage skip rule still "
        "applies. Not applicable with --usage-details; disabled by default.",
    )
    pricing_options.add_argument(
        "--recommend-premium", action="store_true",
        help="Add optional Premium SSD/v2 financial candidates for fully assessed impacted "
        "disks. Requires current disk, attachment, Resource SKU and component-price evidence; "
        "deployment prerequisites still require manual validation.",
    )
    inputs.add_argument(
        "--usage-details", type=nonempty_source, metavar="PATH",
        help="Optional EA/MCA usage CSV/Parquet file, directory, or glob. Selects historical "
        "Standard SSD disks and daily billing tiers, including usage-only disks.",
    )
    collection.add_argument(
        "--skip-unimpacted-from-usage", action="store_true",
        help="Requires --usage-details. Skip Monitor when every requested Standard SSD billing "
        "day's quantity is strictly below its old hourly cap; "
        "missing transaction rows count as zero only on established Standard SSD billing days. "
        "Negative adjustments and ambiguous daily configurations prevent skipping; disabled by default.",
    )
    collection.add_argument(
        "--auth-process-timeout",
        type=int, default=60, metavar="SECONDS",
        help="Timeout for authentication subprocesses for either source (default: 60 seconds).",
    )
    collection.add_argument(
        "--metrics-read-timeout", type=int, default=metrics.DEFAULT_METRICS_READ_TIMEOUT,
        metavar="SECONDS",
        help="HTTP read timeout for metrics requests (default: 120 seconds).",
    )
    collection.add_argument(
        "--estimated-io-size-kib", type=_estimated_io_size, metavar="SIZE",
        help="Assume every Monitor read/write I/O has this representative size in KiB. "
        "Transactions per I/O = ceil(SIZE / 256); default: one transaction per I/O. "
        "Does not adjust billed usage-details quantities.",
    )
    pricing_options.add_argument(
        "--retail-currency", type=_retail_currency, default=None, metavar="CODE",
        help="Currency for public retail transaction prices (default: USD). Cannot be combined with --pricesheet, which supplies its own currency.",
    )
    pricing = pricing_options.add_mutually_exclusive_group()
    pricing.add_argument(
        "--discount", type=_discount, metavar="PERCENT",
        help="Discount percentage off public prices, from 0 to 100. Cannot be combined with --pricesheet.",
    )
    pricing.add_argument(
        "--pricesheet", type=nonempty_source, metavar="PATH",
        help="Customer CSV/Parquet pricesheet file, directory, or glob. Uses its currency and "
        "UnitPrice; missing meter prices fall back to public prices in that currency.",
    )
    scope.add_argument(
        "--end-date", type=_window_date, metavar="YYYY-MM-DD",
        help="Inclusive last UTC day. Default: last observed usage day with --usage-details, "
        "otherwise yesterday UTC.",
    )
    scope.add_argument(
        "--start-date", type=_window_date, metavar="YYYY-MM-DD",
        help="Inclusive first UTC day. Default: first observed usage day with --usage-details, "
        "otherwise 29 days before the end date. Either date can be provided independently.",
    )
    scope.add_argument(
        "--business-entity-method", choices=tuple(BUSINESS_ENTITY_METHODS), metavar="METHOD",
        help=(
            "Optionally enrich with the current EA department or management-group "
            "hierarchy level 0-6. Level 0 is the tenant root; higher levels descend "
            "toward the subscription. Unmapped subscriptions are Unknown; disabled by default."
        ),
    )
    args = parser.parse_args(argv)
    if args.pricesheet is not None and args.retail_currency is not None:
        parser.error("--retail-currency cannot be combined with --pricesheet; the pricesheet determines currency.")
    if args.usage_details is not None and args.query_inactive_disks:
        parser.error("--query-inactive-disks has no effect with --usage-details; historical disks never use inactive-state inference.")
    if args.cache_dir is not None and args.usage_details is None and args.pricesheet is None:
        parser.error("--cache-dir requires --usage-details or --pricesheet.")
    if args.retail_currency is None:
        args.retail_currency = "USD"
    if args.max_workers <= 0:
        parser.error("--max-workers must be greater than zero")
    if args.limit is not None and args.limit <= 0:
        parser.error("--limit must be greater than zero")
    if args.auth_process_timeout <= 0:
        parser.error("--auth-process-timeout must be greater than zero")
    if args.metrics_read_timeout <= 0:
        parser.error("--metrics-read-timeout must be greater than zero")
    if args.skip_unimpacted_from_usage and args.usage_details is None:
        parser.error("--skip-unimpacted-from-usage requires --usage-details")
    if args.start_date is not None and args.end_date is not None and args.start_date > args.end_date:
        parser.error("--start-date must be on or before --end-date")
    try:
        args.window = (
            data.resolve_date_window(args.end_date, start_date=args.start_date)
            if args.usage_details is None else None
        )
    except ValueError as exc:
        parser.error(str(exc))
    return args


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    console = Console(stderr=True)
    logging.basicConfig(
        level=logging.INFO, format="%(message)s",
        handlers=[RichHandler(console=console, show_time=False, show_path=False, markup=False)],
    )
    logging.getLogger("azure").setLevel(logging.WARNING)
    usage_metadata = None
    pricesheet_metadata = None
    pricesheet_source = None
    usage_cache = str(args.cache_dir / "usage") if args.cache_dir is not None else None
    pricesheet_cache = str(args.cache_dir / "pricesheet") if args.cache_dir is not None else None
    if args.usage_details is not None:
        logger.info("Loading usage details from %s", args.usage_details)
        usage_source = usage.load_usage_source(
            args.usage_details, args.subscription_ids, cache_dir=usage_cache,
        )
        usage_metadata = usage_source[1]
        try:
            args.window = data.resolve_date_window(
                args.end_date, start_date=args.start_date,
                usage_bounds=usage.observed_usage_bounds(usage_metadata),
            )
        except ValueError as exc:
            logger.error("%s", exc)
            return 2
    logger.info("Assessment window: %s to %s (exclusive)", args.window.start, args.window.end)
    if args.estimated_io_size_kib is not None:
        logger.info(
            "Monitor I/O size assumption: %g KiB; %d transaction(s) per I/O",
            args.estimated_io_size_kib, transactions_per_io(args.estimated_io_size_kib),
        )
    discovery_currency = "USD" if args.pricesheet is not None else args.retail_currency
    logger.info("Loading public Standard SSD transaction prices in %s", discovery_currency)
    prices = retail.load_transaction_prices(discovery_currency)
    if args.discount is not None:
        prices = retail.apply_discount(prices, args.discount)
    with create_auth_context(
        source=args.credential_source, tenant_id=args.tenant_id,
        process_timeout=args.auth_process_timeout, cache_tokens=True,
    ) as auth:
        logger.info("Authentication %s", auth.description)
        credential = auth.credential
        logger.info("Collecting Standard SSD disk inventory")
        current_inventory = data.RecommendationInventory() if args.recommend_premium else None
        if current_inventory is not None:
            disks = data.collect_inventory(
                credential, args.subscription_ids, recommendation_inventory=current_inventory,
            )
        else:
            disks = data.collect_inventory(credential, args.subscription_ids)
        logger.info("Found %d Standard SSD disks", len(disks))
        if args.usage_details is not None:
            logger.info("Loading historical disks from %s", args.usage_details)
            historical = usage.load_usage_inventory(
                args.usage_details, args.window, args.subscription_ids, source=usage_source,
            )
            del usage_source
            live_count = len(disks)
            disks = usage.merge_usage_inventory(disks, historical)
            usage_only_count = sum(disk.inventory_source == "Usage details" for disk in disks)
            logger.info(
                "Usage-scoped inventory: %d disks, including %d usage-only disks; "
                "%d live-only disks excluded",
                len(disks), usage_only_count, live_count + usage_only_count - len(disks),
            )
        if args.limit is not None:
            logger.warning(
                "Disk limit enabled: selecting %d of %d discovered disks in resource ID order",
                min(args.limit, len(disks)), len(disks),
            )
            disks = disks[:args.limit]
        if args.pricesheet is not None:
            retail.prices_for_disks(disks, prices, discovery_currency)
            logger.info("Loading customer transaction prices from %s", args.pricesheet)
            pricesheet_source = (
                retail.load_pricesheet_source(
                    args.pricesheet, prices, include_components=True, cache_dir=pricesheet_cache,
                )
                if args.recommend_premium else retail.load_pricesheet_source(
                    args.pricesheet, prices, cache_dir=pricesheet_cache,
                )
            )
            prices, args.retail_currency = retail.load_pricesheet_prices(
                args.pricesheet, prices,
                source=pricesheet_source,
                cache_dir=pricesheet_cache,
                required_meter_ids={
                    prices[key].meter_id for disk in disks
                    for key in retail.pricing_keys_for_disk(disk)
                },
            )
            pricesheet_metadata = pricesheet_source[1]
            if not args.recommend_premium:
                pricesheet_source = None
        entity_mapping = None
        if args.business_entity_method is not None:
            logger.info("Collecting business entities using %s", args.business_entity_method)
            entity_mapping = data.load_business_entity_mapping(
                args.business_entity_method, credential,
            )
        assessments = data.assess_disks(
            disks, args.window, credential, max_workers=args.max_workers,
            query_inactive_disks=args.query_inactive_disks, console=console,
            metrics_read_timeout=args.metrics_read_timeout,
            retail_prices=prices, retail_currency=args.retail_currency,
            skip_unimpacted_from_usage=args.skip_unimpacted_from_usage,
            estimated_io_size_kib=args.estimated_io_size_kib,
        )
        recommendation_report = (
            data.collect_recommendations(
                assessments, args.window, credential, transaction_prices=prices,
                currency=args.retail_currency,
                pricesheet_path=args.pricesheet, discount=args.discount,
                current_inventory=current_inventory,
                pricesheet_source=pricesheet_source,
                cache_dir=pricesheet_cache,
            ) if current_inventory is not None else None
        )
        pricesheet_source = None
        frame = data.build_report_frame(assessments, args.window)
        if args.business_entity_method is not None:
            data.enrich_business_entities(
                frame, args.business_entity_method, credential, mapping=entity_mapping,
            )
    excel.write_workbook(
        frame, args.output, excel.ReportContext(
            args.window, subscription_ids=args.subscription_ids,
            tenant_ids=tuple(disk.tenant_id for disk in disks if disk.tenant_id),
            authentication=f"{auth.description}",
            business_entity_method=args.business_entity_method,
            disk_limit=args.limit,
            query_inactive_disks=args.query_inactive_disks,
            metrics_read_timeout=args.metrics_read_timeout,
            retail_currency=args.retail_currency,
            discount=args.discount, pricesheet_path=args.pricesheet,
            usage_details_path=args.usage_details,
            usage_metadata=usage_metadata,
            pricesheet_metadata=pricesheet_metadata,
            recommendations=recommendation_report,
            skip_unimpacted_from_usage=args.skip_unimpacted_from_usage,
            estimated_io_size_kib=args.estimated_io_size_kib,
            public_fallback_meters={
                price.meter_id: price.meter_name for price in prices.values()
                if price.public_fallback
            } if args.pricesheet is not None else None,
        ),
    )
    incomplete = sum(result.status not in SUCCESS_STATUSES for result in assessments)
    logger.info("Wrote %d disks to %s", len(disks), args.output.resolve())
    if incomplete:
        logger.error("Report is incomplete: %d disks could not be fully assessed", incomplete)
        return 1
    if recommendation_report is not None and recommendation_report.operational_failure:
        logger.error("Assessment saved, but optional recommendation collection was incomplete; see diagnostics")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
