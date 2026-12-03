"""Recommend customer-priced storage reservations before and after regional rises."""

from __future__ import annotations

import argparse
import logging
from datetime import date, datetime, timezone
from core.azure_auth import add_auth_arguments

from pricing_updates.shared.cli import (
    BUSINESS_ENTITY_HELP, cache_directory, calendar_date, nonempty_source,
    subscription_ids, xlsx_output,
)
from pricing_updates.storage_reservations.data import BUSINESS_ENTITY_METHODS, entity_mapping, prepare
from pricing_updates.storage_reservations.excel import write_report
from pricing_updates.storage_reservations.recommendations import evaluate


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Works offline unless business-entity pooling is requested.\n"
            f"{BUSINESS_ENTITY_HELP}\n\n"
            "Example:\n"
            "  python -m pricing_updates.storage_reservation_recommendations "
            "--usage-details usage.parquet --pricesheet prices.parquet --scope all --output reservations.xlsx"
        ),
    )
    inputs = parser.add_argument_group("Inputs and output")
    scope = parser.add_argument_group("Recommendation scope")
    planning = parser.add_argument_group("Planning and pricing")
    add_auth_arguments(parser.add_argument_group("Authentication (business-entity pooling only)"))
    inputs.add_argument("--usage-details", required=True, type=nonempty_source, metavar="PATH", help="One complete calendar month of EA/MCA amortized usage; CSV/Parquet file, directory or glob.")
    inputs.add_argument("--pricesheet", required=True, type=nonempty_source, metavar="PATH", help="Customer CSV/Parquet file, directory or glob matching the usage contract/currency and containing RI offers.")
    inputs.add_argument("--output", required=True, type=xlsx_output, metavar="XLSX", help="Excel workbook to create.")
    scope.add_argument("--scope", required=True, choices=("all", "subscriptions", "business-entity"), help="Pool compatible demand across subscriptions, independently per subscription, or within each mapped entity.")
    scope.add_argument("--subscriptions", type=subscription_ids, metavar="ID[,ID...]", help="Filter usage to selected subscription GUIDs; requires --scope subscriptions. Default: all subscriptions in the export.")
    scope.add_argument(
        "--business-entity-method", choices=tuple(BUSINESS_ENTITY_METHODS), metavar="METHOD",
        help="Required only with --scope business-entity. Uses the selected Azure sign-in and current hierarchy; unmapped subscriptions are excluded.",
    )
    planning.add_argument("--initial-horizon", choices=("1y", "3y"), default="3y", help="Initial workbook planning-horizon selector (default: 3y); both 12- and 36-month comparisons are always calculated.")
    planning.add_argument("--purchase-date", type=calendar_date, metavar="YYYY-MM-DD", default=datetime.now(timezone.utc).date(), help="Scenario purchase date, not a usage filter (default: current UTC date). Must precede 2027-02-01.")
    planning.add_argument("--price-protection", action="store_true", help="Cap increased PAYG rates at matching consumption BasePrice; missing caps exclude affected pools. Requires consumption prices in the pricesheet.")
    inputs.add_argument("--cache-dir", type=cache_directory, metavar="DIR", help="Reuse parsed local usage and pricesheets between runs; disabled by default.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.scope == "business-entity" and args.business_entity_method is None:
        parser.error("--scope business-entity requires --business-entity-method.")
    if args.scope != "business-entity" and args.business_entity_method is not None:
        parser.error("--business-entity-method requires --scope business-entity.")
    if args.subscriptions is not None and args.scope != "subscriptions":
        parser.error("--subscriptions requires --scope subscriptions.")
    if args.purchase_date >= date(2027, 2, 1):
        parser.error("--purchase-date must precede 2027-02-01 for the retained reference RI prices.")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    mapping = entity_mapping(
        args.business_entity_method, source=args.credential_source, tenant_id=args.tenant_id,
    )
    prepared = prepare(
        args.usage_details, args.pricesheet, args.scope, args.purchase_date,
        mapping=mapping, price_protection=args.price_protection,
        cache_dir=str(args.cache_dir) if args.cache_dir is not None else None,
        subscriptions=args.subscriptions,
    )
    results = evaluate(prepared, args.purchase_date)
    output = write_report(prepared, results, args.output, initial_horizon=args.initial_horizon)
    logging.info("Saved %s; %s evaluated strategies/status rows.", output, len(results.details))
    for view, rows in results.views.items():
        logging.info("%s: %s profitable recommendations.", view, len(rows))
    if prepared.diagnostics:
        logging.warning("%s diagnostic rows; review excluded/ambiguous pools before purchasing.", len(prepared.diagnostics))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
