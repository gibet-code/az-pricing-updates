# Storage Reservation Recommendations

Identify opportunities for new Storage and Azure NetApp Files (ANF) reserved
instances (RIs) to help mitigate the regional price increase. Compare
reservations against pay-as-you-go (PAYG), **before and after** the increase,
using the same reference-month workload.

Purchasing eligible storage reservations before **1 February 2027** locks in
the reservation price for the reservation term, protecting covered capacity
from the regional increase. This tool helps identify reservation opportunities;
it does not purchase reservations.

> **Disclaimer:** Although this tool is developed by Microsoft employees, it is
> not a Microsoft service or product. It is an independently driven project.
> There are no implicit or explicit obligations related to this project; it is
> provided "as is," with no warranties, and confers no rights.
>
> **Indicative results only:** The figures produced by this tool are estimates
> based on past observed usage and the pricing inputs you supply. They are
> indicative, may still contain mapping or calculation inaccuracies, and actual
> future charges may differ. Validate the results against Azure Cost Management
> and your agreement terms before using them for budgeting, forecasting or
> commercial decisions. They do not replace official Microsoft pricing
> communications.

Entry point: `pricing_updates.storage_reservation_recommendations`.

[All pricing tools and shared setup](../../README.md).
Run every command from the repository root, not this directory.

## Prerequisites

Follow the [shared setup](../../README.md#installation).

| Input | Required | Content |
| --- | --- | --- |
| Usage details | Always | One complete calendar month of EA/MCA amortized usage, as CSV or Parquet files |
| Pricesheet | Always | Customer pricesheet matching the usage contract and currency, including reservation offers |
| Azure credentials | With `--business-entity-method` | Access to the selected EA department or management-group hierarchy |

Use a recent completed calendar month of amortized cost details and a current
pricesheet containing RI offers. Follow the [shared input preparation](../../README.md#preparing-inputs)
and omit `--month` when downloading the pricesheet; historical EA pricesheets
do not include RI prices.

## Running the tool

```powershell
python -m pricing_updates.storage_reservation_recommendations `
  --usage-details ".\inputs\usage" `
  --pricesheet ".\inputs\prices.parquet" `
  --scope all `
  --purchase-date 2026-11-02 `
  --output ".\reports\storage-reservations.xlsx"
```

## Parameters

| Parameter | Required | Effect |
| --- | --- | --- |
| `--usage-details` | Yes | Usage CSV/Parquet file or directory; determines the reference month |
| `--pricesheet` | Yes | Customer pricesheet CSV/Parquet file or directory containing RI offers |
| `--scope` | Yes | `all`, `subscriptions` or `business-entity`; see below |
| `--subscriptions` | No | Comma-separated subscription GUIDs to include; requires `--scope subscriptions`. By default all subscriptions in the export participate |
| `--output` | Yes | Excel workbook (`.xlsx`) to create |
| `--business-entity-method` | For entity scope only | `ea_department_name` or `management_group_hierarchy_level_0` through `_6`; queries the current Azure hierarchy. Rejected with other scopes |
| `--credential-source` | No (`azure-cli`) | Existing `azure-cli` or `azure-powershell` sign-in for business-entity pooling |
| `--tenant-id` | No | Tenant UUID for business-entity pooling; otherwise pins the selected source's default tenant |
| `--initial-horizon` | No (`3y`) | `1y` or `3y`; sets the initial workbook horizon. Both 12- and 36-month comparisons remain available |
| `--purchase-date` | No (UTC run date) | Assumed purchase date; must be before 1 February 2027. Set explicitly for historical analyses |
| `--price-protection` | No | Caps increased PAYG prices using matching consumption `BasePrice` rows; missing required prices exclude the affected comparison |
| `--cache-dir` | No | Reuses parsed usage and pricesheet files between runs |

Run `python -m pricing_updates.storage_reservation_recommendations --help`
for the full option list.

## Inputs and expected results

The report covers eligible capacity in EU West, EU North, France Central,
France South, Norway East, Norway West and Southeast Asia, where regional
increases apply from **1 February 2027**.

| Product | Supported capacity | Reservation size | Supported terms |
| --- | --- | --- | --- |
| Premium SSD | P30/P40/P50/P60/P70/P80 LRS | Whole disks of the same size; no size flexibility | 1Y only |
| Blob / ADLS | Hot, Cool and Archive | 100 TiB or 1 PiB | 1Y / 3Y |
| Azure Files | HDD Hot/Cool and Premium provisioned-v1 | 10 or 100 TiB | 1Y / 3Y |
| ANF | Standard, Premium and Ultra single-encrypted base capacity | 100 TiB or 1 PiB | 1Y / 3Y |

Only the listed capacity types are evaluated, not transactions, retrieval,
metadata, snapshots, backup or replication. Supported terms are evaluated only
when corresponding offers are present in the supplied pricesheet.
`Diagnostics` reports issues encountered within the selected capacity scope,
including missing or conflicting prices. It is not an exhaustive exclusion
inventory: out-of-scope meters and some unsupported offers are filtered out
without individual diagnostic rows.

**Recommendation scope:**

- `all`: combine compatible demand across subscriptions.
- `subscriptions`: calculate recommendations independently per subscription.
  Add `--subscriptions "GUID1,GUID2"` to evaluate only those subscriptions.
  This filters demand; it does not change the required `--scope subscriptions`.
- `business-entity`: combine compatible demand within each mapped entity.
  Unmapped subscriptions are excluded from recommendations and totals, with
  warnings and diagnostics; they are not grouped into `Unknown`.

Billing accounts, billing profiles, currencies, regions and incompatible
reservation types remain separate in every scope. Compatible Blob and ADLS
usage can share a reservation.

## How the calculation works

- PAYG rates come from observed monthly usage cost divided by quantity.
  Reservation costs use the customer pricesheet's `UnitPrice`, not public prices.
- Daily demand is compared with reserved capacity. Excess demand remains PAYG;
  unused reserved capacity is still paid for and cannot offset another day's excess.
- When a pool contains different PAYG rates, remaining PAYG is conservatively
  allocated to the highest-priced demand first; reservation savings are not
  based on preferentially covering the most expensive demand.
- Whole reservation blocks, including combinations of available sizes, are
  compared against staying entirely on PAYG.
- The **12-month** comparison considers 1Y offers. The **36-month** comparison
  considers 3Y offers or a 1Y reservation followed by 24 months of full PAYG.
  Reservations are not assumed to renew.
- Before and After are optimized independently for the lowest full-horizon
  cost. Only plans with positive savings are recommended. After applies the
  regional PAYG increase and optional price protection.

## Workbook

| Worksheet | Contents |
| --- | --- |
| Summary | Savings totals, source metadata and planning-horizon selector |
| Recos Before / Recos After | Recommended purchases under each price regime, sorted by monthly savings |
| Details | Compared strategies, full commitment and full-horizon costs/savings |
| Diagnostics | Excluded usage, unsupported offers and pricing issues |
| Inputs | Run settings, assumptions and source information |

Use the yellow selector on `Summary` to switch between the 12- and 36-month
comparisons. Open in Excel with recalculation enabled; Python does not evaluate
the workbook formulas. Totals remain separate by currency.

**Reading the savings.** Summary and recommendation amounts are monthly values
**while the reservation is active**, not averages over the planning horizon.
A 1Y reservation's savings stop after 12 months even in the 36-month comparison.
Use `Details` for the full-horizon result, including PAYG after expiration.

```text
Monthly savings = Monthly baseline PAYG - (Monthly RI commitment + PAYG overflow)
```

For the same After plan, total savings equal its Before-price savings plus
the price increase avoided. This is not necessarily the savings of the
independently selected Before plan.

## Check opportunities in Azure portal

You can also check reservation savings opportunities in the reservation
purchasing experience in the [Azure portal](https://portal.azure.com/).
Until the increase takes effect on **1 February 2027**, portal comparisons use
current (**Before**) rates, not the tool's modeled **After** scenario.

The tool's recommendations are hints based on the supplied usage details and
pricesheet. Confirm current offers, purchase quotes and reservation scope in
the portal, and assess your expected future utilization before committing.

## Azure login and caching

Without `--business-entity-method`, the report works offline on local files.
Entity mapping requires access to the selected hierarchy. Use `az login` with
`--credential-source azure-cli` (default), or `Connect-AzAccount` with
`--credential-source azure-powershell`. PowerShell needs a saved Az context
visible to a new process. Supply `--tenant-id "<tenant-uuid>"` to select a tenant;
otherwise the selected source's default tenant is resolved once, logged and
pinned. No automatic login, context switching or credential-source fallback
occurs. Other scopes stay offline even when authentication options are supplied.

`--cache-dir` enables usage/pricesheet loader caches. Business-entity mapping remains live.

## Limitations

- Recommendations are indicative opportunities derived from historical usage,
  not guaranteed savings or purchase quotes. Validate them in the Azure portal
  and against your expected future workload before purchasing.
- Only additional coverage of `OnDemand` / `Usage` is evaluated, not already
  reservation-covered usage or an inventory/expiry forecast.
- The reference month is repeated unchanged. Before and After are separate
  price scenarios, not a dated transition forecast. Growth, financing,
  cancellation and renewal are not modeled.
- **PAYG rates stay fixed as reserved coverage increases**, including after
  reservation expiry. Losing a volume discount could therefore reduce actual savings.
- Daily replay assumes uniform demand within each day. Intraday coverage is
  approximate, and missing export files or resources cannot be inferred.
- Baselines are for evaluated reservable capacity, **not the full Storage
  invoice**. Historical snapshot pricing is an estimate, not a fresh purchase
  quote. Business-entity pooling is financial, not automatically a native
  enforceable Azure reservation scope.
