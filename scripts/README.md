# Price sheet and cost details helpers

Download EA/MCA billing data from Azure or convert existing CSV exports to Parquet.
Run the examples from the project root using PowerShell.

| Script | Purpose |
|---|---|
| [download_pricesheet.py](download_pricesheet.py) | Download the full price sheet for an EA billing account or MCA billing profile. |
| [download_cost_details.py](download_cost_details.py) | Download actual or amortized cost details for a month or date range. |
| [convert_pricesheet_to_parquet.py](convert_pricesheet_to_parquet.py) | Convert price sheet CSVs to Parquet. |
| [convert_cost_details_to_parquet.py](convert_cost_details_to_parquet.py) | Convert cost details CSVs to Parquet. |

## Setup and billing selection

Install the project's Python requirements. For downloads, use an existing
`az login` sign-in with `--credential-source azure-cli` (default), or
`Connect-AzAccount` with `--credential-source azure-powershell`.
PowerShell needs a saved Az context visible to a new process.
Use `--tenant-id "<tenant-uuid>"` to select a tenant. Otherwise the selected
source's current default tenant is resolved once, logged and pinned for the run.
There is no automatic login, context change or fallback between sources.
Source and tenant selection do not select a particular account within a tenant.
Authentication subprocesses retain a 60-second timeout. Converters work offline
and do not accept authentication options.

Your identity needs read access to the selected billing data. Without billing
IDs, the downloaders list accessible EA accounts and MCA profiles and ask you
to select one. For automation, specify the target:

```powershell
# EA
python -m scripts.download_pricesheet `
    --ea-billing-account-id "<billing-account-id>" `
    --output ".\exports\pricesheet"

# MCA: supply both IDs
python -m scripts.download_cost_details `
    --mca-billing-account-id "<billing-account-id>" `
    --mca-billing-profile-id "<billing-profile-id>" `
    --month 2026-10 --metric amortized --output ".\exports\cost-details"
```

The same billing options work with either downloader.

## Download price sheets

For shared pricing analyses, use a current price sheet and **omit `--month`**.
The downloader selects the latest available EA period or the current MCA month:

```powershell
python -m scripts.download_pricesheet --output ".\exports\pricesheet"
```

If you specifically need a historical price sheet, `--month` accepts `YYYY-MM`
or `YYYYMM`; arbitrary start/end dates are not supported. Historical EA price
sheets do not include Reserved Instance prices, so they are unsuitable for
RI-dependent analyses.

## Download cost details

For shared pricing analyses, download **amortized cost details for a recent
completed calendar month**. Price Impact and Storage Reservations require
amortized usage. Replace `202610` below with your chosen completed month:

```powershell
python -m scripts.download_cost_details --month 202610 --metric amortized --output ".\exports\cost-details-202610"
```

You can also choose both inclusive dates. Setting the same start and end date
requests one day for investigation, rather than a full-month report input:

```powershell
python -m scripts.download_cost_details `
    --start-date 2026-10-01 --end-date 2026-10-01 `
    --metric amortized `
    --output ".\exports\cost-details-20261001"
```

Do not combine `--month` with start/end dates. Azure supports periods of up to
one month and data from the preceding 13 months.

The script defaults to actual cost, so pass `--metric amortized` explicitly
for the recommended shared export. Reuse that export and the current price
sheet across the reports instead of downloading them for each script.

Metric values `actual` / `ActualCost` and `amortized` / `AmortizedCost` are accepted
case-insensitively.

## Choose the download format

Both downloaders produce a directory of Parquet files by default, one per
downloaded CSV. Add `--csv` to keep CSV output instead:

```powershell
python -m scripts.download_cost_details --month 202610 --metric amortized --output ".\exports\cost-details-csv" --csv
```

The output directory must not already exist. The name `.tmp` is reserved for
temporary staging and cannot be used as the output directory name.

Downloaded Parquet directories can be passed directly to analysis tools.
No separate conversion step is needed.

## Convert existing CSV exports

Both converters accept a CSV file, a directory of CSVs (including
subdirectories), or a glob pattern. The output path determines the default
output shape:

| Output path | Result |
|---|---|
| A directory path | One Parquet file per input CSV. |
| A path ending in `.parquet` | All input CSVs combined into one Parquet file. |

```powershell
# Separate Parquet files
python -m scripts.convert_pricesheet_to_parquet ".\exports\pricesheet-csv" ".\inputs\pricesheet"

# One combined Parquet file
python -m scripts.convert_cost_details_to_parquet ".\exports\cost-details-csv" ".\inputs\cost-details.parquet"
```

Use `--output-type file` or `--output-type directory` to select the output shape
explicitly. File output requires a `.parquet` extension. Combined CSVs must have
compatible columns and the same EA/MCA contract type.

Run any command with `--help` for its full option list.
