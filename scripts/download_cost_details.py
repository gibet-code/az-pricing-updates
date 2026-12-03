"""Download EA/MCA cost details using an existing Azure login and a timePeriod.

Examples (``--output`` must not exist)::

    python -m scripts.download_cost_details --month 2026-09 --output usage
    python -m scripts.download_cost_details --month 202609 --ea-billing-account-id <id> --output usage
    python -m scripts.download_cost_details --month 202609 --output usage --csv   # opt out of Parquet
    python -m scripts.download_cost_details --start-date 2026-09-01 --end-date 2026-09-01 --mca-billing-account-id <id> --mca-billing-profile-id <id> --output usage

Use either --month (YYYY-MM or YYYYMM), or both --start-date and --end-date
(YYYY-MM-DD, inclusive). Only timePeriod requests are sent, including for EA.
Azure limits requests to one month or less and data no older than 13 months.
--metric defaults to ActualCost; AmortizedCost is also supported.

Without account IDs, list accessible EA accounts and MCA/MPA profiles and
select one interactively, just like scripts.download_pricesheet. The same
billing discovery, ARM authentication, retry and safe streaming helpers are
reused. Discovery and generation have no overall timeout; use Ctrl+C to stop
waiting. Individual HTTP requests and credential subprocesses retain their
timeouts.
Authentication uses the selected Azure CLI (az login) or PowerShell
(Connect-AzAccount) sign-in without source fallback. No login prompt is
opened. CLI is the default source; --tenant-id selects a tenant, otherwise the
selected source's default tenant is pinned. Azure SDK logs are
limited to warnings and errors; downloader progress remains visible.

Poll Location, honoring Retry-After with a fixed 10-second minimum wait, then
stream every manifest blob without
ARM credentials, preserving the URL-decoded blob filenames from Azure.
Extensionless blob names receive a .csv extension.
By default convert each native CSV separately to Parquet with the same basename,
using the public converter API, without merging.
Use --csv to keep the original CSV filenames without conversion. Unsafe names
or case-insensitive filename collisions fail before downloading. Parquet dependencies
are checked before contacting Azure; --csv does not require pandas or PyArrow.
Publish the directory only after every part's byte count matches the manifest
and, by default, all Parquet files pass conversion validation. Source CSVs are
removed only after final publication. Any existing destination (even empty
or a link) is rejected before contacting Azure. Missing parent folders are
created and write/atomic rename access is tested using temporary probes, without
creating or removing the final output path. Work is staged under the parent's
.tmp/<unique-job>/ directory. Failed jobs and partial downloads are retained
with their locations logged; successful jobs are cleaned up. HTTP 204 or a
valid empty manifest logs that no data is available and creates an empty output
directory, without replacing an existing destination.
Available disk space is checked against the entire manifest before downloading
any part, then checked again per part. Byte progress is reported at most every
five seconds, plus start/completion, with percentages for each part.
Allow disk space for native CSVs and Parquet output simultaneously.

Cost Details uses API 2026-08-01, verified on EA and MCA: default CSV,
uncompressed. On MCA with 2026-06-01, query format=parquet still returned CSV;
body format/dataFormat fields were rejected. No native Parquet option was
verified. Signed URLs, access tokens and cost rows are not logged or saved
in a manifest.
"""

from __future__ import annotations

import argparse
import logging
import re
import sys
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlsplit

import requests
from azure.core.credentials import TokenCredential
from azure.core.exceptions import AzureError

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.azure_auth import add_auth_arguments

from scripts import download_pricesheet as billing


_API_VERSION = "2026-08-01"


@dataclass(frozen=True)
class _Part:
    url: str
    byte_count: int

    @property
    def filename(self) -> str:
        filename = unquote(urlsplit(self.url).path.rsplit("/", 1)[-1], errors="strict")
        if (
            not filename or filename.endswith((" ", "."))
            or re.search(r'[/\\<>:"|?*\x00-\x1f\x7f]', filename)
            or billing._is_reserved_windows_name(filename)
            or Path(filename).suffix.casefold() not in {"", ".csv"}
        ):
            raise ValueError("Cost-details blob URL must contain a safe CSV filename")
        return filename if Path(filename).suffix else f"{filename}.csv"


def _part_filenames(parts: list[_Part]) -> list[str]:
    names = [part.filename for part in parts]
    if len({name.casefold() for name in names}) != len(names):
        raise ValueError("Cost-details blob filenames collide (case-insensitive)")
    return names


def _date(value: str) -> date:
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise argparse.ArgumentTypeError("Use YYYY-MM-DD")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _metric(value: str) -> str:
    metrics = {
        "actual": "ActualCost",
        "actualcost": "ActualCost",
        "amortized": "AmortizedCost",
        "amortizedcost": "AmortizedCost",
    }
    try:
        return metrics[value.lower()]
    except KeyError:
        raise argparse.ArgumentTypeError(
            "Use actual/ActualCost or amortized/AmortizedCost (case-insensitive)"
        ) from None


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_auth_arguments(parser.add_argument_group("Authentication"))
    accounts = parser.add_mutually_exclusive_group()
    accounts.add_argument("--ea-billing-account-id", "--ea_billing_account_id", type=billing._identifier)
    accounts.add_argument("--mca-billing-account-id", "--mca_billing_account_id", type=billing._identifier)
    parser.add_argument("--mca-billing-profile-id", "--mca_billing_profile_id", type=billing._identifier,
                        help="Billing profile ID (the API calls this billingProfileName).")
    parser.add_argument("--month", type=billing._month, help="YYYY-MM or YYYYMM; exclusive with dates.")
    parser.add_argument("--start-date", "--start_date", type=_date, help="Inclusive YYYY-MM-DD.")
    parser.add_argument("--end-date", "--end_date", type=_date, help="Inclusive YYYY-MM-DD.")
    parser.add_argument("--metric", type=_metric, choices=("ActualCost", "AmortizedCost"), default="ActualCost",
                        help="actual/ActualCost or amortized/AmortizedCost, case-insensitive.")
    parser.add_argument("--output", type=Path, required=True,
                        help="New destination directory; Parquet by default, native CSV with --csv; must not exist.")
    parser.add_argument("--csv", action="store_true",
                        help="Keep native CSV files instead of converting each part to Parquet.")
    args = parser.parse_args(argv)
    if bool(args.mca_billing_account_id) != bool(args.mca_billing_profile_id):
        parser.error("--mca-billing-account-id and --mca-billing-profile-id must be used together, without EA")
    if args.month:
        if args.start_date or args.end_date:
            parser.error("--month cannot be used with --start-date or --end-date")
        args.start_date, args.end_date = args.month
    elif not (args.start_date and args.end_date):
        parser.error("Provide --month or both --start-date and --end-date")
    if args.start_date > args.end_date:
        parser.error("--start-date must not be after --end-date")
    if (args.end_date - args.start_date).days >= 31:
        parser.error("A timePeriod cannot exceed 31 inclusive days")
    if args.output.exists() and not args.output.is_dir():
        parser.error("--output must be a new directory; the destination already exists")
    return args


def _manifest_parts(body: dict[str, Any]) -> list[_Part]:
    manifest = body.get("manifest")
    if not isinstance(manifest, dict):
        raise ValueError("Azure completed cost details without a manifest")
    if str(manifest.get("dataFormat", "")).lower() != "csv" or manifest.get("compressData") is not False:
        raise ValueError("Expected an uncompressed CSV cost-details manifest")
    blobs = manifest.get("blobs")
    count, total = manifest.get("blobCount"), manifest.get("byteCount")
    if (
        not isinstance(blobs, list)
        or type(count) is not int or count != len(blobs)
        or type(total) is not int or total < 0
    ):
        raise ValueError("Invalid cost-details manifest counts")
    parts: list[_Part] = []
    for blob in blobs:
        if not isinstance(blob, dict):
            raise ValueError("Invalid cost-details manifest blob")
        url, size = blob.get("blobLink"), blob.get("byteCount")
        if not isinstance(url, str):
            raise ValueError("Azure returned an invalid HTTPS download URL")
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https" or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.fragment
        ):
            raise ValueError("Azure returned an invalid HTTPS download URL")
        if type(size) is not int or size <= 0:
            raise ValueError("Invalid cost-details blob byte count")
        parts.append(_Part(url, size))
    if sum(part.byte_count for part in parts) != total:
        raise ValueError("Cost-details manifest total does not match blob byte counts")
    _part_filenames(parts)
    return parts


def _report_parts(
    session: requests.Session,
    credential: TokenCredential,
    url: str,
    body: dict[str, Any],
    interval: float,
) -> list[_Part]:
    method = "POST"
    while True:
        response = billing._request(
            session, credential, method, url, interval,
            body=body if method == "POST" else None,
            accepted_statuses=(200, 202, 204), report_name="cost details",
        )
        if response.status_code == 204:
            return []
        result = billing._payload(response)
        status = str(result.get("status", "")).lower()
        if status in {"failed", "canceled", "cancelled"} or result.get("error"):
            error = result.get("error") or {}
            # Do not log the whole response: it can contain signed blob links.
            raise RuntimeError(
                f"Cost-details generation {status or 'failed'}: "
                f"{error.get('code', '')}: {error.get('message', '')}"
            )
        if response.status_code == 200 and status in {"completed", "succeeded"}:
            return _manifest_parts(result)
        if status not in {"", "running", "inprogress", "notstarted", "accepted"}:
            raise RuntimeError(f"Unexpected cost-details status: {status}")
        location = response.headers.get("Location") or response.headers.get("Azure-AsyncOperation")
        if location:
            url, method = billing._arm_url(location), "GET"
        elif method == "POST":
            raise RuntimeError("Azure accepted cost details without a polling URL")
        if response.status_code == 200 and not status:
            raise RuntimeError("Azure returned cost details in an unrecognized format")
        billing._wait(response, interval, "Cost-details generation", status or "pending")


def _check_output(output: Path) -> None:
    billing._check_output_directory(output)


def _download_parts(parts: list[_Part], output: Path, *, csv: bool = False) -> None:
    filenames = _part_filenames(parts)
    convert = None if csv else billing._parquet_converter(pricesheet=False)
    total = sum(part.byte_count for part in parts)
    billing._check_disk_space(output.parent, total, "cost details")
    logging.info("Downloading %d cost-details part(s), %d bytes total", len(parts), total)
    with billing._staging_directory(output) as staging:
        contents = staging / "contents"
        contents.mkdir()
        for part, filename in zip(parts, filenames):
            path = contents / filename
            billing._download(
                part.url, path, expected_bytes=part.byte_count, report_name="cost-details",
            )
        published = contents
        if convert is not None:
            logging.info("Starting cost-details CSV-to-Parquet conversion in temporary staging")
            published = staging / "parquet"
            result = convert(contents, published)
            if len(result.files) != len(parts):
                raise RuntimeError(
                    f"Cost-details conversion produced {len(result.files)} Parquet files; expected {len(parts)}"
                )
            logging.info("Finished cost-details Parquet conversion: %d file(s), %d row(s)", len(parts), result.total_rows)
        billing._publish_directory(published, output)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    billing._configure_logging()
    interactive = not (args.ea_billing_account_id or args.mca_billing_account_id)
    if interactive and not sys.stdin.isatty():
        logging.error(
            "No billing target given and stdin is not interactive; pass "
            "--ea-billing-account-id or --mca-billing-account-id/--mca-billing-profile-id"
        )
        return 1
    try:
        _check_output(args.output)
        if not args.csv:
            billing._parquet_converter(pricesheet=False)
        with billing._credential(
            source=args.credential_source, tenant_id=args.tenant_id,
        ) as credential, requests.Session() as session:
            if interactive:
                target = billing._choose_target(billing._list_targets(
                    session, credential, billing._POLL_INTERVAL,
                ))
            else:
                target = billing._Target(
                    args.ea_billing_account_id or args.mca_billing_account_id,
                    "", args.mca_billing_profile_id,
                )
            scope = f"/providers/Microsoft.Billing/billingAccounts/{quote(target.account_id, safe='')}"
            if target.profile_id is not None:
                scope += f"/billingProfiles/{quote(target.profile_id, safe='')}"
            url = (
                f"{billing._ARM}{scope}/providers/Microsoft.CostManagement/"
                f"generateCostDetailsReport?api-version={_API_VERSION}"
            )
            body = {
                "metric": args.metric,
                "timePeriod": {"start": args.start_date.isoformat(), "end": args.end_date.isoformat()},
            }
            logging.info("Requesting %s cost details: %s to %s", args.metric, args.start_date, args.end_date)
            parts = _report_parts(session, credential, url, body, billing._POLL_INTERVAL)
            if not parts:
                args.output.mkdir()
                logging.info("No cost details available for the requested period")
            else:
                _download_parts(parts, args.output, csv=args.csv)
                logging.info("Saved %d cost-details %s file(s) to %s", len(parts), "CSV" if args.csv else "Parquet", args.output)
    except (AzureError, OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        logging.error("%s", exc)
        return 1
    except KeyboardInterrupt:
        logging.error("Interrupted")
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
