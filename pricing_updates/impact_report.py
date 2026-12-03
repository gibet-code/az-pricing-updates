"""Report regional and legacy VM price-change impacts from Azure usage data.

Usage:
    python -m pricing_updates.impact_report --usage-details <usage-path> \
        --output <report.xlsx> \
        [--reservation-inventory <reservedInstances.csv>] \
        [--pricesheet <pricesheet-path>] \
        [--price-protection] \
        [--ri-price-evolution] \
        [--experimental-impact-dashboard] \
        [--resource-impact] \
        [--ri-price-evolution-horizon-months <months>] \
        [--ri-price-evolution-fiscal-year-start-month <month>] \
        [--cache-dir <directory>] \
        [--business-entity-method <method>]

The usage input may be a CSV file, Parquet file, directory, or glob accepted
by :func:`core.usage_data.load_usage_details`.
"""

from __future__ import annotations

import argparse
import logging
import os
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from time import perf_counter
from typing import Literal

from azure.core.credentials import TokenCredential

from core.azure_auth import CREDENTIAL_SOURCES, create_auth_context, validate_tenant_id

from pricing_updates.shared import pricing_rules
from pricing_updates.shared.cli import (
    BUSINESS_ENTITY_HELP, BUSINESS_ENTITY_METHODS, cache_directory,
    path_argument, xlsx_output,
)
from pricing_updates.price_impact import data, excel, impact, resources, ri_evolution


logger = logging.getLogger(__name__)

def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Estimate regional and legacy VM price changes from local EA/MCA amortized usage.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Use one complete calendar month as the forecast reference; other periods produce a warning.\n"
            "No Azure login is needed unless business-entity mapping is requested.\n"
            f"{BUSINESS_ENTITY_HELP}\n\n"
            "Example:\n"
            "  python -m pricing_updates.impact_report --usage-details usage.parquet --output impact.xlsx"
        ),
    )
    inputs = parser.add_argument_group("Inputs and output")
    pricing = parser.add_argument_group("Pricing and forecasts")
    reporting = parser.add_argument_group("Reporting and caching")
    inputs.add_argument(
        "--usage-details", required=True, metavar="PATH",
        type=path_argument,
        help="Usage CSV, Parquet file, directory, or glob to load.",
    )
    inputs.add_argument(
        "--output",
        type=xlsx_output, metavar="XLSX",
        required=True,
        help="Path of the Excel workbook to create.",
    )
    inputs.add_argument(
        "--reservation-inventory",
        type=path_argument, metavar="CSV",
        help=(
            "Azure reservation inventory CSV; required for RI forecasting. "
            "Enriches reservation dates and VM sizes. Requires amortized usage "
            "without Purchase or Refund rows."
        ),
    )
    inputs.add_argument(
        "--pricesheet",
        type=path_argument, metavar="PATH",
        help=(
            "EA/MCA pricesheet CSV/Parquet file, directory or glob matching the usage contract. "
            "Required for price protection and RI forecasting; also adds pricesheet tabs."
        ),
    )
    pricing.add_argument(
        "--price-protection",
        action="store_true",
        help=(
            "Apply EA or MCA PAYG BasePrice protection to Storage and Virtual "
            "Machines usage and forecast PAYG fallbacks. Requires --pricesheet. "
            "Unavailable caps leave calculations unprotected with statuses/warnings."
        ),
    )
    pricing.add_argument(
        "--ri-price-evolution",
        dest="price_evolution",
        action="store_true",
        help=(
            "Add monthly price evolution for existing VM RI usage and "
            "unused commitment only, with RI/SP/PAYG expiration fallbacks. "
            "Requires --pricesheet and --reservation-inventory."
        ),
    )
    reporting.add_argument(
        "--experimental-impact-dashboard",
        action="store_true",
        help=(
            "Add an experimental interactive Impact Explorer tab and monthly "
            "source data, including reservation identities. Requires "
            "--ri-price-evolution. Existing report tabs are unchanged."
        ),
    )
    pricing.add_argument(
        "--ri-price-evolution-horizon-months",
        dest="price_evolution_horizon_months",
        type=int,
        default=None, metavar="MONTHS",
        help=(
            "Number of monthly periods in the RI price-evolution forecast "
            "(default: 18). Requires --ri-price-evolution."
        ),
    )
    pricing.add_argument(
        "--ri-price-evolution-fiscal-year-start-month",
        dest="fiscal_year_start_month",
        type=int,
        choices=range(1, 13),
        default=None,
        metavar="MONTH",
        help=(
            "First month of the RI forecast fiscal year, from 1 (January) to 12 "
            "(December). Default: 1. Requires --ri-price-evolution."
        ),
    )
    reporting.add_argument(
        "--cache-dir",
        type=cache_directory, metavar="DIR",
        help=(
            "Optional shared cache directory for parsed usage and "
            "pricesheets, reused between runs on the same inputs. Caching "
            "is disabled by default."
        ),
    )
    reporting.add_argument(
        "--credential-source", choices=CREDENTIAL_SOURCES, default="azure-cli",
        help="Azure authentication source for business-entity enrichment (default: azure-cli).",
    )
    reporting.add_argument(
        "--tenant-id", type=validate_tenant_id, metavar="TENANT",
        help="Tenant UUID for Azure access; otherwise pin the selected source's current default tenant.",
    )
    reporting.add_argument(
        "--business-entity-method",
        choices=tuple(BUSINESS_ENTITY_METHODS), metavar="METHOD",
        help=(
            "Add current Azure business-entity enrichment. Requires an existing Azure sign-in and "
            "hierarchy access. Unmapped subscriptions remain Unknown; disabled by default."
        ),
    )
    reporting.add_argument(
        "--resource-impact", action="store_true",
        help="Add an optional Non-RI Resource Pricing Impact worksheet.",
    )
    reporting.add_argument(
        "--resource-impact-coverage-percent", type=float, default=None, metavar="PERCENT",
        help="Individual impact coverage within each selected grouping level (default: 80). Requires --resource-impact.",
    )
    reporting.add_argument(
        "--resource-impact-absolute-threshold", type=float, default=None, metavar="AMOUNT",
        help=(
            "Also retain resources reaching this impact in the pricing currency "
            "for the usage period. No default; 0 disables the safeguard. Requires --resource-impact."
        ),
    )
    reporting.add_argument(
        "--resource-impact-group-by", choices=tuple(resources.GROUPING_COLUMNS),
        default=None, metavar="LEVEL",
        help=(
            "Resource selection and consolidation level: none, business-entity, "
            "subscription (default), or resource-group. Requires --resource-impact."
        ),
    )
    reporting.add_argument(
        "--keep-no-impact-details",
        action="store_true",
        help=(
            "Keep non-impacting rows in the Storage and Virtual Machines "
            "worksheets for troubleshooting. By default, only impacted rows "
            "are exported."
        ),
    )
    args = parser.parse_args(argv)
    resource_tuning = (
        args.resource_impact_coverage_percent is not None
        or args.resource_impact_absolute_threshold is not None
    )
    if not args.resource_impact and (
        resource_tuning or args.resource_impact_group_by is not None
    ):
        parser.error("Resource impact options require --resource-impact.")
    if args.resource_impact_group_by == "none" and resource_tuning:
        parser.error("Resource grouping 'none' cannot be combined with coverage or threshold options.")
    if (
        args.resource_impact_group_by == "business-entity"
        and args.business_entity_method is None
    ):
        parser.error("Business-entity resource grouping requires --business-entity-method.")
    if args.resource_impact_coverage_percent is None:
        args.resource_impact_coverage_percent = 80
    if args.resource_impact_group_by is None:
        args.resource_impact_group_by = "subscription"
    try:
        resources.ResourceImpactOptions(
            group_by=args.resource_impact_group_by,
            coverage_percent=args.resource_impact_coverage_percent,
            absolute_threshold=args.resource_impact_absolute_threshold,
        )
    except ValueError as exc:
        parser.error(str(exc))
    if not args.price_evolution and (
        args.price_evolution_horizon_months is not None
        or args.fiscal_year_start_month is not None
    ):
        parser.error("RI horizon and fiscal-year options require --ri-price-evolution.")
    if args.price_evolution_horizon_months is None:
        args.price_evolution_horizon_months = 18
    if args.fiscal_year_start_month is None:
        args.fiscal_year_start_month = 1
    if args.experimental_impact_dashboard and not args.price_evolution:
        parser.error("--experimental-impact-dashboard requires --ri-price-evolution.")
    if args.price_protection and args.pricesheet is None:
        parser.error("--price-protection requires --pricesheet.")
    if args.price_evolution and args.pricesheet is None:
        parser.error("--ri-price-evolution requires --pricesheet.")
    if args.price_evolution and args.reservation_inventory is None:
        parser.error("--ri-price-evolution requires --reservation-inventory.")
    if args.price_evolution_horizon_months < 1:
        parser.error("--ri-price-evolution-horizon-months must be at least 1.")
    return args


LOG_FORMAT = "[%(levelname)s] %(message)s"
YELLOW = "\x1b[33m"
COLOR_RESET = "\x1b[0m"


class _WarningColorFormatter(logging.Formatter):
    """Show warning records in yellow."""

    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        if record.levelno == logging.WARNING:
            return f"{YELLOW}{text}{COLOR_RESET}"
        return text


def _use_color(stream: object) -> bool:
    """Color only interactive terminals, and honor NO_COLOR."""
    isatty = getattr(stream, "isatty", None)
    return bool(isatty and isatty()) and "NO_COLOR" not in os.environ


def _enable_windows_ansi() -> None:
    """Turn on ANSI escape processing for classic Windows consoles."""
    if os.name != "nt":
        return
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-12)  # STD_ERROR_HANDLE
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)
    except Exception:  # Color is cosmetic; never fail the report for it.
        pass


def _configure_logging() -> None:
    handler = logging.StreamHandler()
    if _use_color(handler.stream):
        _enable_windows_ansi()
        handler.setFormatter(_WarningColorFormatter(LOG_FORMAT))
    else:
        handler.setFormatter(logging.Formatter(LOG_FORMAT))
    logging.basicConfig(level=logging.INFO, handlers=[handler])


@contextmanager
def _log_phase(phase: str, operation: str) -> Generator[None, None, None]:
    started = perf_counter()
    logger.info("[%s] Starting: %s", phase, operation)
    yield
    logger.info(
        "[%s] Completed: %s (%.2fs)", phase, operation, perf_counter() - started,
    )


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    _configure_logging()
    logging.getLogger("azure").setLevel(logging.WARNING)

    started = perf_counter()
    with _log_phase("validate", "Validating requested options"):
        cache_dir: Path | None = args.cache_dir
        usage_cache_dir = cache_dir / "usage" if cache_dir is not None else None
        logger.info(
            "[validate] Cache: %s",
            cache_dir.resolve() if cache_dir is not None else "disabled",
        )
        price_evolution_enabled = bool(
            getattr(args, "price_evolution", False)
        )
        experimental_dashboard = bool(
            getattr(args, "experimental_impact_dashboard", False)
        )
        logger.info(
            "[validate] Optional work: %s",
            "; ".join(
                f"{name}={'enabled' if enabled else 'skipped'}"
                for name, enabled in (
                    ("reservation inventory", args.reservation_inventory is not None),
                    ("pricesheet", args.pricesheet is not None),
                    ("price protection", args.price_protection),
                    ("RI forecast", price_evolution_enabled),
                    ("experimental dashboard", experimental_dashboard),
                    ("resource impact", args.resource_impact),
                    ("business entities", args.business_entity_method is not None),
                )
            ),
        )
    reservation_inventory = None
    if args.reservation_inventory is not None:
        with _log_phase(
            "validate",
            f"Loading reservation inventory from {args.reservation_inventory}",
        ):
            reservation_inventory = data.load_reservation_inventory(
                args.reservation_inventory
            )
            logger.info(
                "[validate] Loaded %d reservation inventory rows",
                len(reservation_inventory),
            )
    credential: TokenCredential | None = None

    def get_credential() -> TokenCredential:
        nonlocal credential
        if credential is None:
            auth = create_auth_context(
                source=args.credential_source, tenant_id=args.tenant_id,
            )
            logger.info(
                "[usage] Authentication source: %s; tenant: %s (%s)",
                auth.source, auth.tenant_id,
                "explicit" if args.tenant_id is not None else "current default",
            )
            credential = auth.credential
        return credential

    price_protection_contract_type: Literal["ea", "mca"] | None = None
    resource_storage = None
    resource_vm = None
    pricing_contract_type: Literal["ea", "mca"] | None = None
    if args.price_protection or price_evolution_enabled:
        with _log_phase("validate", "Detecting the usage contract"):
            detected_contract_type = data.get_usage_contract_type(
                str(args.usage_details)
            )
            if detected_contract_type not in {"ea", "mca"}:
                raise ValueError(
                    "Cannot enable contract-aware pricing because the usage "
                    "contract type could not be detected: "
                    f"{detected_contract_type!r}."
                )
            pricing_contract_type = detected_contract_type
            if args.price_protection:
                price_protection_contract_type = pricing_contract_type
            logger.info("[validate] Detected %s usage contract", pricing_contract_type)
    with _log_phase("usage", f"Loading Storage usage from {args.usage_details}"):
        storage_usage, usage_metadata = data.load_storage_usage(
            args.usage_details,
            price_protection_contract_type=price_protection_contract_type,
            cache_dir=usage_cache_dir,
            **({"include_resources": True} if args.resource_impact else {}),
        )
        logger.info("[usage] Loaded %d aggregated Storage rows", len(storage_usage))
        if args.resource_impact:
            resource_storage_usage = storage_usage
            storage_usage = data.without_resource_dimensions(storage_usage)
            resource_storage = impact.prepare_storage_report(resource_storage_usage)
            del resource_storage_usage
    with _log_phase("impact", "Preparing Storage impacts"):
        storage_report = impact.prepare_storage_report(
            storage_usage,
            reservation_inventory=reservation_inventory,
        )
    ri_evolution.warn_if_usage_period_is_not_single_complete_month(usage_metadata)
    if args.price_protection or price_evolution_enabled:
        with _log_phase("validate", "Checking loaded usage contract metadata"):
            metadata_contract_type = data.validate_price_protection_contract(
                usage_metadata
            )
            if metadata_contract_type != pricing_contract_type:
                raise ValueError(
                    "Detected usage contract type changed during loading: "
                    f"{pricing_contract_type} -> "
                    f"{metadata_contract_type}."
                )
    with _log_phase("usage", f"Loading VM usage from {args.usage_details}"):
        vm_usage = data.load_vm_usage(
            args.usage_details,
            include_offer_id=pricing_contract_type == "ea",
            include_product_order_name=(
                pricing_contract_type == "mca"
            ),
            cache_dir=usage_cache_dir,
            **({"include_resources": True} if args.resource_impact else {}),
        )
        logger.info("[usage] Loaded %d aggregated VM rows", len(vm_usage))
        if args.resource_impact:
            resource_vm_usage = vm_usage
            vm_usage = data.without_resource_dimensions(vm_usage)
            resource_vm = impact.prepare_vm_report(resource_vm_usage)
            del resource_vm_usage
    with _log_phase("impact", "Preparing VM impacts"):
        vm_report = impact.prepare_vm_report(
            vm_usage,
            reservation_inventory=reservation_inventory,
        )
    price_evolution_vm_report = (
        vm_report.copy() if price_evolution_enabled else None
    )
    ri_report = None
    with _log_phase("validate", "Validating currency and analysis scope"):
        pricing_currency = impact.get_single_pricing_currency(
            storage_report,
            vm_report,
        )
        if price_evolution_vm_report is not None:
            ri_report = ri_evolution.select_ri_price_evolution_usage(
                price_evolution_vm_report
            )
            if usage_metadata.usage_end_date is None:
                raise ValueError(
                    "RI price evolution requires the usage period end date."
                )
            logger.info("[validate] Selected %d VM RI analysis rows", len(ri_report))
        logger.info("[validate] Pricing currency: %s", pricing_currency)
    if not args.keep_no_impact_details:
        storage_row_count = len(storage_report)
        vm_row_count = len(vm_report)
        storage_report, vm_report = impact.remove_no_impact_details(
            storage_report,
            vm_report,
        )
        logger.info(
            "[impact] Removed %d non-impacting Storage rows and %d non-impacting "
            "Virtual Machines rows",
            storage_row_count - len(storage_report),
            vm_row_count - len(vm_report),
        )
    storage_pricesheet_report = None
    vm_pricesheet_report = None
    pricesheet_metadata = None
    if args.pricesheet is not None:
        with _log_phase(
            "pricesheet", f"Loading Storage and VM prices from {args.pricesheet}",
        ):
            (
                storage_pricesheet_report,
                vm_pricesheet_report,
                pricesheet_metadata,
            ) = data.load_report_pricesheets(
                storage_report,
                (
                    price_evolution_vm_report
                    if price_evolution_vm_report is not None
                    else vm_report
                ),
                args.pricesheet,
                cache_dir=cache_dir / "pricesheet" if cache_dir is not None else None,
            )
            data.validate_matching_contract_types(
                usage_metadata,
                pricesheet_metadata,
            )
            logger.info(
                "[pricesheet] Selected %d Storage and %d VM price rows",
                len(storage_pricesheet_report), len(vm_pricesheet_report),
            )
            if args.price_protection and not data.pricesheets_have_base_prices(
                storage_pricesheet_report, vm_pricesheet_report,
            ):
                logger.warning(
                    "[pricesheet] Price protection was requested but no "
                    "BasePrice value appears in the selected Storage and VM "
                    "pricesheet rows. Either the pricesheet is incomplete or "
                    "your agreement does not offer price protection; impacts "
                    "will be calculated without protection."
                )
    if args.price_protection:
        with _log_phase("impact", "Applying current-usage price protection"):
            if (
                storage_pricesheet_report is None
                or vm_pricesheet_report is None
            ):
                raise ValueError(
                    "Price protection requires a loaded pricesheet."
                )
            storage_report = impact.add_storage_base_prices(
                storage_report,
                storage_pricesheet_report,
                price_protection_contract_type,
            )
            vm_report = impact.add_vm_base_prices(
                vm_report,
                vm_pricesheet_report,
                price_protection_contract_type,
            )
            if resource_storage is not None and resource_vm is not None:
                resource_storage = impact.add_storage_base_prices(
                    resource_storage, storage_pricesheet_report,
                    price_protection_contract_type,
                )
                resource_vm = impact.add_vm_base_prices(
                    resource_vm, vm_pricesheet_report,
                    price_protection_contract_type,
                )
    if ri_report is not None:
        with _log_phase("validate", "Validating RI forecast pricing inputs"):
            if vm_pricesheet_report is None or pricing_contract_type is None:
                raise ValueError(
                    "RI price evolution requires a VM pricesheet and a supported "
                    "usage contract."
                )
            ri_evolution.validate_price_evolution_price_columns(
                ri_report, vm_pricesheet_report,
            )
            if args.price_protection:
                pricing_rules.validate_base_price_columns(
                    ri_report,
                    vm_pricesheet_report,
                    pricing_contract_type,
                    policy=pricing_rules.BasePricePolicy.RI_PAYG_FALLBACK,
                    context="RI price evolution",
                )
    if args.business_entity_method is not None:
        with _log_phase(
            "usage",
            f"Collecting business entities using {args.business_entity_method}",
        ):
            business_entity_mapping = data.get_business_entity_mapping(
                BUSINESS_ENTITY_METHODS[args.business_entity_method],
                credential=get_credential(),
            )
            for prepared_report in (
                storage_report, vm_report, ri_report, resource_storage, resource_vm,
            ):
                if prepared_report is not None:
                    impact.add_business_entity_column(
                        prepared_report, business_entity_mapping,
                    )
            logger.info(
                "[usage] Received %d subscription business-entity mappings",
                len(business_entity_mapping),
            )
    resource_result = None
    if resource_storage is not None and resource_vm is not None:
        with _log_phase("resources", "Calculating resource impact"):
            resource_result = resources.build_resource_impact(
                resource_storage, resource_vm,
                options=resources.ResourceImpactOptions(
                    group_by=args.resource_impact_group_by,
                    coverage_percent=args.resource_impact_coverage_percent,
                    absolute_threshold=args.resource_impact_absolute_threshold,
                ),
                reference_storage=storage_report, reference_vm=vm_report,
            )
            logger.info(
                "[resources] Prepared %d rows: %d individual resources, "
                "%d consolidated resources, %d unattributed buckets",
                len(resource_result.rows), resource_result.individual_resources,
                resource_result.consolidated_resources, resource_result.unattributed_buckets,
            )
        resource_storage = resource_vm = None
    price_evolution_result = None
    if ri_report is not None:
        with _log_phase("forecast", "Calculating RI price evolution"):
            if (
                vm_pricesheet_report is None
                or pricing_contract_type is None
            ):
                raise ValueError(
                    "RI price evolution requires collected prices and a "
                    "supported usage contract."
                )
            price_evolution_result = ri_evolution.build_price_evolution(
                ri_report,
                vm_pricesheet_report,
                usage_metadata,
                horizon_months=getattr(
                    args, "price_evolution_horizon_months", 18,
                ),
                fiscal_year_start_month=getattr(
                    args, "fiscal_year_start_month", 1,
                ),
                contract_type=pricing_contract_type,
                price_protection_enabled=args.price_protection,
                include_reservation_details=experimental_dashboard,
            )
            logger.info(
                "[forecast] Produced %d projection rows and %d chart-data rows "
                "over %d months",
                len(price_evolution_result.projection),
                len(price_evolution_result.chart_data),
                price_evolution_result.horizon_months,
            )
    with _log_phase("workbook", f"Writing report to {args.output}"):
        excel.write_report(
            storage_report,
            vm_report,
            args.output,
            vm_pricesheet_report,
            storage_pricesheet_report=storage_pricesheet_report,
            usage_metadata=usage_metadata,
            pricing_currency=pricing_currency,
            price_protection_enabled=args.price_protection,
            price_evolution=price_evolution_result,
            reservation_inventory=reservation_inventory,
            pricesheet_metadata=pricesheet_metadata,
            **({"resource_impact": resource_result} if resource_result is not None else {}),
        )
        logger.info(
            "[workbook] Wrote %d Storage rows, %d Virtual Machines rows, %d Storage "
            "pricesheet rows, and %d VM pricesheet rows",
            len(storage_report),
            len(vm_report),
            (
                len(storage_pricesheet_report)
                if storage_pricesheet_report is not None
                else 0
            ),
            len(vm_pricesheet_report) if vm_pricesheet_report is not None else 0,
        )
    if experimental_dashboard:
        with _log_phase("dashboard", "Building Impact Explorer"):
            from pricing_updates.price_impact import dashboard

            if price_evolution_result is None:
                raise ValueError("Impact Explorer requires an RI forecast.")
            dashboard_data = dashboard.build_dashboard_data(
                storage_report,
                vm_report,
                price_evolution_result,
                reservation_inventory=reservation_inventory,
            )
            dashboard.add_dashboard(
                args.output,
                dashboard_data,
                pricing_currency=pricing_currency,
                fiscal_year_start_month=args.fiscal_year_start_month,
            )
            logger.info(
                "[dashboard] Added Impact Explorer with %d source rows",
                len(dashboard_data),
            )
    logger.info(
        "[complete] Report written to %s (%.2fs total)",
        args.output.resolve(), perf_counter() - started,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
