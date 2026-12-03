"""Download the full EA/MCA Azure price sheet using an existing Azure login.

Examples (``--output`` must not exist)::

    python -m scripts.download_pricesheet --ea-billing-account-id <id> --output pricesheet
    python -m scripts.download_pricesheet --mca-billing-account-id <id> --mca-billing-profile-id <id> --month 2026-09 --output pricesheet
    python -m scripts.download_pricesheet --month 202609 --output pricesheet   # pick from a list
    python -m scripts.download_pricesheet --month 202609 --output pricesheet --csv   # opt out of Parquet

With no account parameters (interactive terminal only), the accessible EA billing
accounts and MCA/MPA billing profiles are listed (Microsoft.Billing
2022-10-01-privatepreview billingAccounts with $expand; profiles fall back to the
2024-04-01 billingProfiles list when the expansion is empty) and one is selected
by number.

Authentication uses the selected existing Azure CLI (az login) or PowerShell
(Connect-AzAccount) sign-in, defaulting to CLI, without source fallback.
Use --tenant-id to select a tenant; otherwise the current default is pinned.
No login prompt is opened and no default context is changed. Azure SDK logs are
limited to warnings and errors; downloader progress remains visible.

--month accepts YYYY-MM or YYYYMM; arbitrary start/end dates are not supported.
Without --month, EA discovers the latest available YYYYMM period, including pagination, using
Microsoft.Billing's 2022-10-01-privatepreview billingPeriods endpoint (the version
advertised by ARM and verified against an EA account), and MCA requests the
current month. An explicit month selects an EA billing period or sends MCA's
startDate/endDate query parameters for the first/last calendar dates. The MCA
parameters are undocumented but verified against the portal and live API.
The billing-profile endpoint returns the full catalog, not an invoice-only
price sheet. MCA is requested with format=csv (its default is JSON; EA already
returns CSV). Both downloads use Cost Management 2026-06-01. For EA only, a
non-current billing period logs a warning: Reserved Instance prices are absent.

Generation can return HTTP 200 while still running, or HTTP 202. Polling follows
Location (or Azure-AsyncOperation), honors Retry-After with a fixed 10-second
minimum wait, and continues until a download URL is returned. Without a polling
URL, a running HTTP 200 is polled by repeating the original POST. Discovery and
generation have no overall timeout; use Ctrl+C to stop waiting. Individual HTTP
requests and credential subprocesses retain their timeouts.

The downloaded ZIP is extracted in bounded memory using Python's standard
library. By default, each CSV is converted to Parquet using the public converter
API, preserving filenames/subdirectories with a .parquet extension and without
combining parts. Use --csv to keep native CSVs instead. Parquet dependencies are
checked before contacting Azure; --csv does not require pandas or PyArrow.
Unsafe paths, links,
duplicate names, non-CSV files and corrupt archives are rejected. The output
directory is published only after extraction and, by default, validated conversion
succeed. ZIP/CSV staging is removed only after final publication. On failure,
original CSVs and any partial Parquet files remain in staging.
Before contacting Azure, existing destinations
(even empty directories or links) are rejected. Missing parent folders are
created, and writing/atomic rename access is tested using temporary probes only.
The final output path is never created or removed during preflight.
Work is staged in the parent's .tmp/<unique-job>/ directory on the same
filesystem for atomic publication. Failed jobs, including partial downloads,
are retained and their locations logged; successful jobs are cleaned up.
Allow disk space for the ZIP, extracted CSVs and Parquet output simultaneously.
Downloads report byte progress at most every five seconds, plus start/completion,
with percentages when the size is known. Available space is checked before
downloading a known-size archive and before extraction.
Signed URLs and access tokens are not logged. Requires billing price-sheet
read permissions.
"""

from __future__ import annotations

import argparse
import calendar
import logging
import math
import os
import re
import shutil
import stat
import sys
import zipfile
import zlib
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path, PurePosixPath, PureWindowsPath
from time import monotonic, sleep
from typing import TYPE_CHECKING, Any, BinaryIO
from urllib.parse import quote, urlencode, urljoin, urlsplit
from uuid import uuid4

import requests
from azure.core.credentials import TokenCredential
from azure.core.exceptions import AzureError

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.azure_auth import CredentialSource, add_auth_arguments, create_auth_context
from scripts._staging_cleanup import remove_staging_directory

if TYPE_CHECKING:
    from scripts._parquet_conversion import ConversionResult


_ARM = "https://management.azure.com"
_API_VERSION = "2026-06-01"
_POLL_INTERVAL = 10
_PERIODS_API_VERSION = "2022-10-01-privatepreview"
_ACCOUNTS_API_VERSION = "2022-10-01-privatepreview"
_ACCOUNTS_EXPAND = "billingProfiles/invoiceSections,billingProfiles,billingProfiles/customers,subscriptions,soldTo"
_PROFILES_API_VERSION = "2024-04-01"
_EA_AGREEMENTS = {"EnterpriseAgreement"}
_MCA_AGREEMENTS = {"MicrosoftCustomerAgreement", "MicrosoftPartnerAgreement"}
_RETRY_STATUSES = {429, 500, 502, 503, 504}


def _configure_logging() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    for name in ("azure", "azure.identity", "azure.core"):
        logging.getLogger(name).setLevel(logging.WARNING)


@contextmanager
def _credential(
    *, source: CredentialSource = "azure-cli", tenant_id: str | None = None,
) -> Iterator[TokenCredential]:
    with create_auth_context(
        source=source, tenant_id=tenant_id, process_timeout=60,
    ) as auth:
        logging.info("Authentication %s", auth.description)
        yield auth.credential


def _arm_url(url: str) -> str:
    absolute = urljoin(_ARM, url)
    parsed = urlsplit(absolute)
    if (
        parsed.scheme != "https"
        or parsed.hostname != "management.azure.com"
        or parsed.port not in (None, 443)
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ValueError("Azure returned a polling/page URL outside the ARM endpoint")
    return absolute


def _payload(response: requests.Response) -> dict[str, Any]:
    if not response.content:
        return {}
    body = response.json()
    if not isinstance(body, dict):
        raise ValueError("Expected a JSON object from Azure")
    return body


def _wait(
    response: requests.Response, interval: float,
    report_name: str = "Price-sheet generation", status: str = "pending",
) -> None:
    waits = [interval]
    for name in (
        "Retry-After",
        "x-ms-ratelimit-microsoft.consumption-retry-after",
        "x-ms-ratelimit-microsoft.costmanagement-clienttype-retry-after",
        "x-ms-ratelimit-microsoft.costmanagement-entity-retry-after",
        "x-ms-ratelimit-microsoft.costmanagement-tenant-retry-after",
    ):
        raw = response.headers.get(name)
        if raw is None:
            continue
        try:
            delay = float(raw)
        except ValueError:
            delay = (
                parsedate_to_datetime(raw) - datetime.now(timezone.utc)
            ).total_seconds()
        if not math.isfinite(delay):
            raise ValueError(f"Invalid {name} delay from Azure")
        waits.append(delay)
    delay = max(waits)
    logging.log(
        logging.WARNING if response.status_code in _RETRY_STATUSES else logging.INFO,
        "%s: %s (HTTP %d); checking again in %.1fs",
        report_name, status, response.status_code, delay,
    )
    sleep(delay)


def _request(
    session: requests.Session,
    credential: TokenCredential,
    method: str,
    url: str,
    interval: float,
    *,
    body: dict[str, Any] | None = None,
    accepted_statuses: tuple[int, ...] = (200, 202),
    report_name: str = "price-sheet",
) -> requests.Response:
    url = _arm_url(url)
    while True:
        token = credential.get_token(f"{_ARM}/.default").token
        try:
            response = session.request(
                method, url,
                headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                timeout=120,
                allow_redirects=False,
                **({"json": body} if body is not None else {}),
            )
        except requests.RequestException as exc:
            raise RuntimeError(f"Azure {report_name} request failed (connection/timeout)") from exc
        if response.status_code in _RETRY_STATUSES:
            _wait(response, interval, f"Azure {report_name} request", "retrying")
            continue
        if response.status_code not in accepted_statuses:
            raise RuntimeError(
                f"Azure {report_name} request failed (HTTP {response.status_code}): "
                f"{response.text}"
            )
        return response


def _get_all(
    session: requests.Session,
    credential: TokenCredential,
    url: str,
    interval: float,
) -> list[dict[str, Any]]:
    """Return every item of an ARM list response, following nextLink."""
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    while url:
        if url in seen:
            raise RuntimeError("Azure returned a repeated page")
        seen.add(url)
        body = _payload(_request(session, credential, "GET", url, interval))
        items.extend(body.get("value") or [])
        url = body.get("nextLink")
    return items


@dataclass(frozen=True)
class _Target:
    """An EA billing account (no profile) or one MCA/MPA billing profile."""

    account_id: str
    account_name: str
    profile_id: str | None = None
    profile_name: str | None = None

    @property
    def label(self) -> str:
        if self.profile_id is None:
            return f"[EA]  {self.account_name} (account {self.account_id})"
        return (
            f"[MCA] {self.account_name} / {self.profile_name} "
            f"(account {self.account_id}, profile {self.profile_id})"
        )


def _list_targets(
    session: requests.Session,
    credential: TokenCredential,
    interval: float,
) -> list[_Target]:
    query = urlencode({
        "$expand": _ACCOUNTS_EXPAND,
        "includeCAID": "true",
        "includeAllOrgs": "false",
        "api-version": _ACCOUNTS_API_VERSION,
    })
    accounts = _get_all(
        session, credential,
        f"{_ARM}/providers/Microsoft.Billing/billingAccounts?{query}", interval,
    )
    targets: list[_Target] = []
    for account in accounts:
        properties = account.get("properties") or {}
        agreement = properties.get("agreementType")
        account_id = account["name"]
        account_name = properties.get("displayName") or account_id
        if agreement in _EA_AGREEMENTS:
            targets.append(_Target(account_id, account_name))
        elif agreement in _MCA_AGREEMENTS:
            profiles = properties.get("billingProfiles")
            if isinstance(profiles, dict):
                profiles = profiles.get("value")
            if not profiles:
                # The expansion is not guaranteed to be populated; ask the dedicated endpoint.
                profiles = _get_all(
                    session, credential,
                    f"{_ARM}/providers/Microsoft.Billing/billingAccounts/"
                    f"{quote(account_id, safe='')}/billingProfiles"
                    f"?api-version={_PROFILES_API_VERSION}",
                    interval,
                )
            for profile in profiles:
                profile_properties = profile.get("properties") or {}
                # `name` can be an internal GUID; systemId is the short billing-profile ID.
                profile_id = profile_properties.get("systemId") or profile["name"]
                targets.append(_Target(
                    account_id, account_name, profile_id,
                    profile_properties.get("displayName") or profile_id,
                ))
    return targets


def _choose_target(targets: list[_Target]) -> _Target:
    if not targets:
        raise RuntimeError("No EA billing account or MCA billing profile is accessible to this identity")
    print("Available billing targets:")
    for number, target in enumerate(targets, start=1):
        print(f"  {number:>2}) {target.label}")
    while True:
        try:
            answer = input(f"Select a target (1-{len(targets)}, q to quit): ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            raise RuntimeError("Selection cancelled") from None
        if answer in {"q", "quit"}:
            raise RuntimeError("Selection cancelled")
        if answer.isascii() and answer.isdigit() and 1 <= int(answer) <= len(targets):
            return targets[int(answer) - 1]
        print(f"Invalid selection: enter a number from 1 to {len(targets)}, or q.")


def _latest_ea_period(
    session: requests.Session,
    credential: TokenCredential,
    scope: str,
    interval: float,
) -> str:
    url = f"{_ARM}{scope}/billingPeriods?api-version={_PERIODS_API_VERSION}"
    periods: list[str] = []
    for period in _get_all(session, credential, url, interval):
        name = period["name"]
        if not isinstance(name, str) or len(name) != 6 or not name.isascii():
            raise ValueError("Azure returned an invalid EA billing period")
        datetime.strptime(name, "%Y%m")
        periods.append(name)
    if not periods:
        raise RuntimeError("No billing periods are available for this EA account")
    return max(periods)


def _report_url(
    session: requests.Session,
    credential: TokenCredential,
    url: str,
    interval: float,
) -> str:
    method = "POST"
    while True:
        response = _request(session, credential, method, url, interval)
        body = _payload(response)
        status = str(body.get("status", "")).lower()
        properties = body.get("properties") or {}
        # Location polling (MCA) completes with HTTP 200 and the report under publishedEntity.
        published = (body.get("publishedEntity") or {}).get("properties") or {}
        if body.get("errorMessage"):
            raise RuntimeError(f"Price-sheet generation failed: {body['errorMessage']}")
        if status in {"failed", "canceled", "cancelled"}:
            raise RuntimeError(f"Price-sheet generation {status}: {body.get('error') or properties}")
        report = (
            body.get("downloadUrl")
            or properties.get("downloadUrl")
            or properties.get("reportUrl")
            or published.get("downloadUrl")
        )
        if report:
            if not isinstance(report, str) or urlsplit(report).scheme != "https":
                raise ValueError("Azure returned an invalid HTTPS download URL")
            return report
        if status in {"completed", "succeeded"}:
            raise RuntimeError("Azure completed the price sheet without a download URL")
        if method == "GET" and response.status_code == 200 and not status:
            # On a polling URL, 200 means finished; looping would never end.
            raise RuntimeError(
                "Azure completed the price sheet in an unrecognized format "
                f"(response fields: {sorted(body)})"
            )
        if status not in {"", "running", "inprogress", "notstarted", "accepted"}:
            raise RuntimeError(f"Unexpected price-sheet status: {status}")
        location = response.headers.get("Location") or response.headers.get("Azure-AsyncOperation")
        if location:
            url = _arm_url(location)
            method = "GET"
        _wait(response, interval, "Price-sheet generation", status or "pending")


def _create_temp(output: Path) -> tuple[Path, BinaryIO]:
    """Exclusively create a sibling temp file with a single attempt.

    tempfile.NamedTemporaryFile retries PermissionError ~10,000 times on Windows,
    which looks like a hang in unwritable folders such as C:\\.
    """
    path = output.with_name(f".{output.name}.{uuid4().hex}.part")
    return path, open(path, "xb")


def _check_output_writable(output: Path) -> None:
    """Fail before the (slow) generation if the output location can't be written."""
    path: Path | None = None
    try:
        output.parent.mkdir(parents=True, exist_ok=True)
        path, handle = _create_temp(output)
        with handle:
            handle.write(b"\0")
    except OSError as exc:
        raise RuntimeError(
            f"Cannot write to output folder '{output.parent}': {exc.strerror or exc}"
        ) from exc
    finally:
        if path is not None:
            path.unlink(missing_ok=True)


def _require_new_output(output: Path) -> None:
    if os.path.normcase(output.name) == os.path.normcase(".tmp"):
        raise ValueError("Output directory name '.tmp' is reserved for temporary staging; choose another name")
    if os.path.lexists(output):
        raise FileExistsError(f"Output destination already exists: '{output}'; choose a new directory")


def _create_staging_directory(output: Path) -> Path:
    root = output.absolute().parent / ".tmp"
    if root.is_symlink():
        raise ValueError(f"Temporary staging directory must not be a link: '{root}'")
    root.mkdir(parents=True, exist_ok=True)
    staging = root / f"{output.name}.{uuid4().hex}.part"
    staging.mkdir()
    return staging


def _check_output_directory(output: Path) -> None:
    _require_new_output(output)
    _check_output_writable(output)
    probe: Path | None = None
    rename_probe = output.absolute().with_name(f".{output.name}.{uuid4().hex}.probe")
    try:
        probe = _create_staging_directory(output)
        _check_output_writable(probe / "access-check")
        os.rename(probe, rename_probe)
        remove_staging_directory(rename_probe)
    except OSError as exc:
        raise RuntimeError(
            f"Cannot prepare output directory '{output}' before contacting Azure "
            f"while testing temporary staging and atomic rename access: {exc}. "
            "Check permissions and applications that may be locking the folder."
        ) from exc
    finally:
        for path in (probe, rename_probe):
            if path is not None and path.exists():
                try:
                    remove_staging_directory(path)
                except OSError as exc:
                    logging.warning("Cannot remove temporary access-check directory '%s': %s", path, exc)


@contextmanager
def _staging_directory(output: Path) -> Generator[Path, None, None]:
    _require_new_output(output)
    staging = _create_staging_directory(output)
    completed = False
    try:
        yield staging
        completed = True
    finally:
        if completed:
            try:
                remove_staging_directory(staging)
            except OSError as exc:
                raise RuntimeError(
                    f"Report published, but temporary files could not be removed from '{staging}': {exc}"
                ) from exc
        else:
            logging.warning("Report not completed; temporary files retained at %s", staging)


def _publish_directory(staging: Path, output: Path) -> None:
    try:
        _require_new_output(output)
        os.rename(staging, output)
    except OSError as exc:
        raise OSError(
            f"Cannot atomically publish report to '{output}': {exc}. "
            "Check folder permissions or applications locking the destination."
        ) from exc


def _check_disk_space(directory: Path, required: int, report_name: str) -> None:
    free = shutil.disk_usage(directory).free
    if required > free:
        raise OSError(
            f"Not enough disk space for {report_name}: "
            f"need {required} bytes, available {free} bytes"
        )


def _download_progress(name: str, size: int, total: int | None) -> None:
    if total is None:
        logging.info("Downloading %s: %d bytes", name, size)
    else:
        logging.info("Downloading %s: %d / %d bytes (%.1f%%)", name, size, total, 100 * size / total)


def _download(
    url: str, output: Path, *,
    expected_bytes: int | None = None,
    report_name: str = "price-sheet",
) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        logging.info("Starting %s download to temporary staging file %s", report_name, output.name)
        # A separate, unauthenticated request keeps the ARM bearer token off storage.
        with requests.get(url, stream=True, timeout=(30, 120)) as response:
            if response.status_code != 200:
                raise RuntimeError(f"Report download failed (HTTP {response.status_code})")
            total = expected_bytes
            # Requests decodes HTTP compression, so its wire length is not a CSV size.
            if total is None and response.headers.get("Content-Encoding", "identity").lower() == "identity":
                raw_length = response.headers.get("Content-Length")
                if raw_length is not None:
                    try:
                        total = int(raw_length)
                    except ValueError as exc:
                        raise RuntimeError("Invalid report Content-Length") from exc
            if total is not None:
                if total <= 0:
                    raise RuntimeError(f"Azure returned an empty or invalid {report_name} download size")
                _check_disk_space(output.parent, total, report_name)
            _download_progress(output.name, 0, total)
            last_progress = monotonic()
            temporary, handle = _create_temp(output)
            with handle:
                size = 0
                for chunk in response.iter_content(chunk_size=1024 * 1024):
                    size += len(chunk)
                    if total is not None and size > total:
                        raise RuntimeError("Report download size mismatch: received more bytes than expected")
                    handle.write(chunk)
                    now = monotonic()
                    if now - last_progress >= 5 and size != total:
                        _download_progress(output.name, size, total)
                        last_progress = now
            if size == 0:
                raise RuntimeError(f"Azure returned an empty {report_name} download")
            if total is not None and size != total:
                raise RuntimeError(
                    f"Report download size mismatch: expected {total} bytes, got {size}"
                )
        os.replace(temporary, output)
        _download_progress(output.name, size, total)
        logging.info("Downloaded %s to temporary staging file %s (%d bytes)", report_name, output.name, size)
    except requests.RequestException as exc:
        raise RuntimeError("Report download failed (connection/timeout)") from exc
    finally:
        if temporary is not None and temporary.exists():
            logging.warning("Partial download retained at %s", temporary)


def _is_reserved_windows_name(name: str) -> bool:
    # Check on every platform without pathlib's removed is_reserved() API.
    return re.fullmatch(
        r"CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9\u00b9\u00b2\u00b3]",
        name.partition(".")[0].rstrip(" ").upper(),
    ) is not None


def _extract_zip(archive_path: Path, destination: Path) -> int:
    with zipfile.ZipFile(archive_path) as archive:
        files: list[tuple[zipfile.ZipInfo, Path]] = []
        seen: set[str] = set()
        for info in archive.infolist():
            path = PurePosixPath(info.filename)
            if (
                not path.parts or path.is_absolute()
                or PureWindowsPath(info.filename).drive or "\\" in info.filename
                or any(
                    part in {".", ".."} or part.endswith((" ", "."))
                    or re.search(r'[<>:"|?*]', part)
                    or _is_reserved_windows_name(part)
                    for part in path.parts
                )
                or stat.S_ISLNK(info.external_attr >> 16)
            ):
                raise ValueError("Price-sheet ZIP contains an unsafe path or link")
            key = path.as_posix().casefold()
            if key in seen:
                raise ValueError("Price-sheet ZIP contains duplicate paths")
            seen.add(key)
            if info.is_dir():
                continue
            if path.suffix.lower() != ".csv" or info.file_size <= 0:
                raise ValueError("Price-sheet ZIP must contain nonempty CSV files only")
            files.append((info, destination.joinpath(*path.parts)))
        if not files:
            raise ValueError("Price-sheet ZIP contains no CSV files")
        _check_disk_space(
            destination, sum(info.file_size for info, _ in files), "price-sheet ZIP extraction",
        )
        for info, output in files:
            output.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info) as source, open(output, "xb") as target:
                shutil.copyfileobj(source, target, length=1024 * 1024)
            if output.stat().st_size != info.file_size:
                raise RuntimeError("Extracted price-sheet size does not match the ZIP entry")
        return len(files)


def _parquet_converter(*, pricesheet: bool) -> Callable[[Path, Path], ConversionResult]:
    try:
        if pricesheet:
            from scripts.convert_pricesheet_to_parquet import convert_pricesheet_to_parquet
            return convert_pricesheet_to_parquet
        from scripts.convert_cost_details_to_parquet import convert_cost_details_to_parquet
        return convert_cost_details_to_parquet
    except ImportError as exc:
        raise RuntimeError(
            f"Parquet conversion is unavailable: {exc}. "
            "Install the project requirements (including pandas and pyarrow), "
            "or use --csv to download native CSV files."
        ) from exc


def _download_directory(url: str, output: Path, *, csv: bool = False) -> None:
    convert = None if csv else _parquet_converter(pricesheet=True)
    output = output.absolute()
    with _staging_directory(output) as staging:
        archive = staging / "download.zip"
        contents = staging / "contents"
        contents.mkdir()
        _download(url, archive)
        logging.info("Starting price-sheet ZIP extraction into temporary staging")
        try:
            count = _extract_zip(archive, contents)
        except (zipfile.BadZipFile, EOFError, zlib.error) as exc:
            raise RuntimeError("Azure returned an invalid price-sheet ZIP") from exc
        logging.info("Finished price-sheet ZIP extraction: %d CSV file(s)", count)
        published = contents
        if convert is not None:
            logging.info("Starting price-sheet CSV-to-Parquet conversion in temporary staging")
            published = staging / "parquet"
            result = convert(contents, published)
            if len(result.files) != count:
                raise RuntimeError(
                    f"Price-sheet conversion produced {len(result.files)} Parquet files; expected {count}"
                )
            logging.info("Finished price-sheet Parquet conversion: %d file(s), %d row(s)", count, result.total_rows)
        _publish_directory(published, output)
        logging.info("Saved %d price-sheet %s file(s) to %s", count, "CSV" if csv else "Parquet", output)


def _identifier(value: str) -> str:
    if not value.strip() or "/" in value or "\\" in value:
        raise argparse.ArgumentTypeError("Provide an ID, not a display name or ARM resource path")
    return value.strip()


def _month(value: str) -> tuple[date, date]:
    if not re.fullmatch(r"[0-9]{4}-?[0-9]{2}", value):
        raise argparse.ArgumentTypeError("Use YYYY-MM or YYYYMM")
    compact = value.replace("-", "")
    try:
        year, month = int(compact[:4]), int(compact[4:])
        return date(year, month, 1), date(year, month, calendar.monthrange(year, month)[1])
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_auth_arguments(parser.add_argument_group("Authentication"))
    accounts = parser.add_mutually_exclusive_group()
    accounts.add_argument("--ea-billing-account-id", "--ea_billing_account_id", type=_identifier)
    accounts.add_argument("--mca-billing-account-id", "--mca_billing_account_id", type=_identifier)
    parser.add_argument("--mca-billing-profile-id", "--mca_billing_profile_id", type=_identifier,
                        help="Billing profile ID (the API calls this billingProfileName).")
    parser.add_argument("--month", type=_month,
                        help="YYYY-MM or YYYYMM; default: latest EA period / current MCA month.")
    parser.add_argument("--output", type=Path, required=True,
                        help="New destination directory; Parquet by default, native CSV with --csv; must not exist.")
    parser.add_argument("--csv", action="store_true",
                        help="Keep native CSV files instead of converting each part to Parquet.")
    args = parser.parse_args(argv)
    if bool(args.mca_billing_account_id) != bool(args.mca_billing_profile_id):
        parser.error("--mca-billing-account-id and --mca-billing-profile-id must be used together, without EA")
    if args.output.exists() and not args.output.is_dir():
        parser.error("--output must be a new directory; the destination already exists")
    return args


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    _configure_logging()
    interactive = not (args.ea_billing_account_id or args.mca_billing_account_id)
    if interactive and not sys.stdin.isatty():
        logging.error(
            "No billing target given and stdin is not interactive; pass "
            "--ea-billing-account-id or --mca-billing-account-id/--mca-billing-profile-id"
        )
        return 1
    try:
        _check_output_directory(args.output)
        if not args.csv:
            _parquet_converter(pricesheet=True)
        with _credential(
            source=args.credential_source, tenant_id=args.tenant_id,
        ) as credential, requests.Session() as session:
            if interactive:
                target = _choose_target(_list_targets(
                    session, credential, _POLL_INTERVAL,
                ))
            else:
                target = _Target(
                    args.ea_billing_account_id or args.mca_billing_account_id,
                    "", args.mca_billing_profile_id,
                )
            scope = f"/providers/Microsoft.Billing/billingAccounts/{quote(target.account_id, safe='')}"
            if target.profile_id is None:
                period = args.month[0].strftime("%Y%m") if args.month else _latest_ea_period(
                    session, credential, scope, _POLL_INTERVAL,
                )
                logging.info("Requesting EA billing period: %s", period)
                if period != datetime.now(timezone.utc).strftime("%Y%m"):
                    logging.warning(
                        "EA billing period %s is not the current billing period; "
                        "Reserved Instance (RI) prices will be absent",
                        period,
                    )
                scope += f"/billingPeriods/{period}"
            else:
                scope += f"/billingProfiles/{quote(target.profile_id, safe='')}"
                logging.info(
                    "Requesting MCA price sheet: %s",
                    args.month[0].strftime("%Y-%m") if args.month else "current month",
                )
            url = f"{_ARM}{scope}/providers/Microsoft.CostManagement/pricesheets/default/download?api-version={_API_VERSION}"
            if target.profile_id is not None:
                # MCA returns JSON files unless CSV is requested; EA already returns CSV.
                url += "&format=csv"
                if args.month:
                    start, end = args.month
                    url += f"&startDate={start.isoformat()}&endDate={end.isoformat()}"
            report = _report_url(session, credential, url, _POLL_INTERVAL)
            _download_directory(report, args.output, csv=args.csv)
    except (AzureError, OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        logging.error("%s", exc)
        return 1
    except KeyboardInterrupt:
        logging.error("Interrupted")
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
