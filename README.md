# Azure Pricing Tools

Three independent reports help assess Azure pricing changes and possible savings.
Choose the entry point matching the question; these tools do not migrate resources
or purchase reservations.

> **Disclaimer:** Although the Azure Pricing Tools are developed by
> Microsoft employees, it is not a Microsoft service or product. It is an
> independently driven project. There are no implicit or explicit obligations
> related to this project; it is provided "as is," with no warranties, and
> confers no rights.
>
> **Indicative results only:** The figures produced by these tools are estimates
> based on past observed usage and on the pricing inputs you supply (usage
> export, pricesheet, reservation inventory). They are indicative, may still
> contain mapping or calculation inaccuracies, and actual future charges may
> differ. Validate the results against Azure Cost Management and your agreement
> terms before using them for budgeting, forecasting or commercial decisions.
> They do not replace official Microsoft pricing communications.

## Tools and entry points

| Tool | Entry point (`python -m ...`) | Purpose | Azure access |
| --- | --- | --- | --- |
| [Pricing Impact Report](pricing_updates/price_impact/README.md) | `pricing_updates.impact_report` | Regional/legacy VM increases, optional resource impact view, price protection and existing VM RI forecasting | Only for optional business-entity mapping |
| [Standard SSD Transaction Cap Impact](pricing_updates/ssd_cap_change/README.md) | `pricing_updates.standard_ssd_transaction_impact` | Changed transaction caps and optional Premium SSD/v2 financial candidates | Inventory, metrics and current pricing |
| [Storage Reservation Recommendations](pricing_updates/storage_reservations/README.md) | `pricing_updates.storage_reservation_recommendations` | Identify Storage/ANF reservation opportunities to mitigate the regional price increase | Only for optional business-entity mapping |

The [Storage Reservation Recommendations](pricing_updates/storage_reservations/README.md) tool
uses your usage details to identify potential storage RI opportunities.
Purchasing eligible storage reservations before **1 February 2027** locks in
the reservation price for the reservation term, helping mitigate the regional
increase for covered capacity.

## Prerequisites

- Python 3.10 or newer; Git, or download the repository as a ZIP.
- Azure CLI ([installation guide](https://learn.microsoft.com/cli/azure/install-azure-cli))
  or Azure PowerShell with Az.Accounts for live Azure operations.
  Offline file-based analysis does not require login.
- Your own EA/MCA exports where required. See each tool's prerequisites for
  contract, currency, date-window, role and completeness requirements.

## Installation

The commands in this document are PowerShell. On Linux or macOS, adapt the
paths and activate the environment with `source .venv/bin/activate`.

```powershell
git clone https://github.com/gibet-code/az-pricing-updates.git
cd az-pricing-updates
python -m venv ".venv"
& ".\.venv\Scripts\Activate.ps1"
python -m pip install -r ".\requirements.txt"
python -m pricing_updates.impact_report --help
python -m pricing_updates.standard_ssd_transaction_impact --help
python -m pricing_updates.storage_reservation_recommendations --help
```

## Preparing inputs

Live operations accept `--credential-source azure-cli|azure-powershell`
(default: `azure-cli`) and optional `--tenant-id "<tenant-uuid>"`.
Sign in beforehand with `az login` or `Connect-AzAccount`; PowerShell requires
a saved context visible to a new process. Without a tenant argument, the
selected source's default tenant is resolved once, logged and pinned.
Tools do not sign in, change contexts or fall back between sources.
Offline report paths do not acquire credentials or resolve tenants.

All three tools require `--output`. Usage exports are supplied with
`--usage-details` (required for Price Impact and Storage Reservations, optional
for SSD Cap Change). `--cache-dir` optionally reuses parsed local exports;
it never caches live Azure inventory, metrics or current public prices.

Use the [price sheet and cost details helpers](scripts/README.md) to download
EA/MCA billing data as Parquet. Download **amortized cost details for a recent
completed calendar month** and a **current price sheet**. Price Impact and
Storage Reservations require amortized usage, so it is the recommended choice
for shared inputs.

Omit `--month` for price sheets to use automatic period selection. Replace
`2026-10` below with a recent completed month for cost details:

```powershell
python -m scripts.download_pricesheet --output ".\inputs\pricesheet"
python -m scripts.download_cost_details --month 2026-10 --metric amortized --output ".\inputs\cost-details"
```

Download these inputs once and reuse them across the reports. Pass the cost
details directory as `--usage-details` and the price sheet directory as
`--pricesheet` where applicable. The helper guide also covers
authentication, billing selection, CSV output and conversion of existing CSVs.

## License

This project is licensed under the [Apache License 2.0](LICENSE).
Third-party components remain subject to their respective licenses.
