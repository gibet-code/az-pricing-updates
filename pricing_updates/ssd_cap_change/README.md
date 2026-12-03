# Standard SSD Transaction Cap Impact

Estimate the cost impact of Standard SSD managed-disk transaction-cap changes
effective **3 December 2026**, using Azure Monitor activity. Optionally compare
the cost of keeping Standard SSD with moving to Premium SSD or Premium SSD v2.
The tool does not migrate disks or change Azure resources.

> **Disclaimer:** Although this tool is developed by Microsoft employees, it is
> not a Microsoft service or product. It is an independently driven project.
> There are no implicit or explicit obligations related to this project; it is
> provided "as is," with no warranties, and confers no rights.
>
> **Indicative results only:** The figures produced by this tool are estimates
> based on past observed activity and the pricing inputs you supply. They are
> indicative, may still contain mapping or calculation inaccuracies, and actual
> future charges may differ. Validate the results against Azure Cost Management
> and your agreement terms before using them for budgeting, forecasting or
> commercial decisions. They do not replace official Microsoft pricing
> communications.

Entry point: `pricing_updates.standard_ssd_transaction_impact`.

[All pricing tools and shared setup](../../README.md).
Run every command from the repository root, not this directory.

## Announcement scope

This tool models Microsoft's announced Standard SSD managed-disk transaction
billing change, effective **3 December 2026**. It reflects that announcement
only. If a later announcement changes the scope, caps or date, the tool must
be updated accordingly. The notification is available in the Azure portal
under [Service Health > Health advisories](https://aka.ms/AzureServiceHealthAdvisories),
tracking ID **MQR7-KK0**.

**Higher hourly paid-transaction caps.** The maximum number of transactions
charged per hour increases for Standard SSD tiers E1 through E80, with separate
updated caps for LRS and ZRS redundancy. Workloads exceeding the current caps
may therefore incur higher transaction charges, which may first appear on
the December 2026 invoice.

The announcement does **not** change:

- The list price per Standard SSD transaction.
- The rule that transactions above the applicable hourly cap are not charged.
- Standard SSD managed-disk performance.
- Billing for managed-disk types other than Standard SSD.

Azure Monitor metrics can help estimate workload activity. Review other
[managed disk types](https://learn.microsoft.com/azure/virtual-machines/disks-types)
when assessing price-performance alternatives; this tool's optional Premium
comparisons are financial estimates, not migration approval.

## Prerequisites

Follow the [shared setup](../../README.md#installation).

| Input or access | Required | Content |
| --- | --- | --- |
| Azure CLI or PowerShell sign-in | Always | Read access to disk inventory and Azure Monitor metrics; Reader on the target subscriptions is a straightforward starting point |
| Azure Retail Prices API | Always | Public pricing and transaction meter identification, including when a customer pricesheet is supplied |
| Usage details | Optional | EA/MCA usage CSV/Parquet file, directory or glob for historical disk scope and configuration |
| Customer pricesheet | Optional | EA/MCA CSV/Parquet file, directory or glob for negotiated prices |
| Additional Azure access | With optional enrichment | EA department or management-group visibility for entity mapping; current Compute SKU availability for Premium recommendations |

## Running the tool

Assess the last 30 complete UTC days:

```powershell
az login
python -m pricing_updates.standard_ssd_transaction_impact `
  --output ".\reports\standard_ssd_transaction_impact.xlsx"
```

Use historical usage and customer prices, with optional Premium recommendations:

```powershell
python -m pricing_updates.standard_ssd_transaction_impact `
  --usage-details ".\inputs\usage.parquet" `
  --pricesheet ".\inputs\prices.parquet" `
  --recommend-premium `
  --output ".\reports\standard_ssd_with_recommendations.xlsx"
```

Without `--subscriptions`, the tool uses the identity's accessible subscriptions
in the selected authentication tenant. Use `--limit` for a smaller trial run.

## Parameters

| Parameter | Default | Effect |
| --- | --- | --- |
| `--output` | Required | Excel workbook to create; close an existing workbook in Excel before replacing it |
| `--cache-dir` | Disabled | Reuse parsed local usage and pricesheets; requires `--usage-details` or `--pricesheet` |
| `--subscriptions` | Accessible subscriptions | Comma-separated subscription GUIDs |
| `--credential-source` | `azure-cli` | Existing sign-in: `azure-cli` or `azure-powershell`; no source fallback |
| `--tenant-id` | Selected source's default tenant | Tenant UUID to pin for the run |
| `--start-date` | Usage start, or 29 days before the end date | Inclusive first UTC day, `YYYY-MM-DD` |
| `--end-date` | Usage end, or yesterday UTC | Inclusive last UTC day, `YYYY-MM-DD` |
| `--usage-details` | Disabled | Select historical Standard SSD disks and daily configurations from usage exports |
| `--skip-unimpacted-from-usage` | Disabled | Requires usage details; skip metrics for disks meeting the usage-based zero-impact rule below |
| `--pricesheet` | Disabled | Use customer `UnitPrice` rates; cannot be combined with `--discount` |
| `--retail-currency` | `USD` | Public pricing currency, such as `EUR`; cannot be combined with `--pricesheet`, which supplies its own currency |
| `--discount` | Disabled | Percentage off public prices, from 0 to 100; for example, `20` applies an 80% price multiplier |
| `--recommend-premium` | Disabled | Add Premium SSD/v2 financial candidates and exclusion diagnostics |
| `--business-entity-method` | Disabled | `ea_department_name` or `management_group_hierarchy_level_0` through `_6` |
| `--estimated-io-size-kib` | One transaction per I/O | Positive representative I/O size; transactions per I/O are rounded up in 256-KiB blocks |
| `--query-inactive-disks` | Disabled | Query metrics instead of inferring zero activity from an inactive disk state; cannot be combined with `--usage-details` |
| `--limit` | Disabled | Assess the first N disks in resource-ID order; totals cover only those disks |
| `--max-workers` | `8` | Maximum concurrent metric batches |
| `--auth-process-timeout` | `60` | Timeout in seconds for authentication subprocesses for either source |
| `--metrics-read-timeout` | `120` | HTTP read timeout in seconds for Monitor requests |

Dates must select completed UTC days within **93-day Monitor retention**.
With usage details, omitted date bounds come from the export; explicit bounds
must stay within its observed range. Equal start/end dates select one full day.

Run `python -m pricing_updates.standard_ssd_transaction_impact --help`
for the full option list.

## Inputs and expected results

| You provide | You get |
| --- | --- |
| Azure scope and optional dates | Standard SSD LRS/ZRS inventory, estimated before/after transaction costs and coverage diagnostics |
| + `--usage-details` | Usage-scoped inventory, including historical disks and daily configuration changes |
| + `--pricesheet` | Customer transaction rates, with explicit same-currency public fallback where needed |
| + `--recommend-premium` | Premium SSD/v2 financial candidates and reasons for exclusions |
| + `--business-entity-method` | Current business-entity enrichment and summary breakdown |

With usage details, only disks with Standard SSD usage in the selected dates
are assessed; live-only disks are not added. Historical disks may be deleted,
converted or inaccessible, so usable metrics are not guaranteed.

Unmapped business entities are reported as `Unknown` with a warning.
Entity lookup or permission failures stop the run rather than silently
assigning `Unknown`.

## How the calculation works

Hourly Monitor read/write operation averages estimate the workload. For each
observed hour:

```text
Estimated I/O operations = (Read operations/sec + Write operations/sec) * 3600
Estimated transactions  = Estimated I/O operations * Transactions per I/O
Billable before         = min(Estimated transactions, Old hourly cap)
Billable after          = min(Estimated transactions, New hourly cap)
Cost impact             = (Billable after - Billable before) * Applicable transaction price
```

Hourly results are summed over the assessment period. Both cap regimes use the
same workload, regardless of whether the period crosses 3 December 2026.
The default assessment covers transaction costs, not provisioned disk capacity.

By default, one I/O is treated as one transaction. With
`--estimated-io-size-kib`, 512 KiB means two transactions per I/O and 1024 KiB
means four. The size is assumed for every Monitor read/write I/O, not measured
from the workload. It does not multiply billed usage-details quantities.

## Workbook

| Worksheet | Contents |
| --- | --- |
| Impact summary | Period cost impact, disk counts, incomplete assessments and subscription/entity breakdowns |
| Impact disk inventory | Per-disk caps, estimated quantities and costs, coverage, quantity source, status and warnings |
| Recommendations | Optional Premium configurations, comparisons and monthly-equivalent savings |
| Recommendation Diagnostics | Optional exclusions and missing configuration or pricing evidence |
| Assumptions | Run settings, pricing sources, modeling assumptions and cap reference |

**Reading the results:**

- Transaction cost impact covers the selected period, not an automatic monthly estimate.
- `Complete` means an estimate was produced, not necessarily that activity was
  measured or that the disk is impacted. Check **Quantity Source**: `Monitor`,
  `Usage details` or `Assumed zero`.
- `Partial` covers only usable observations; totals include these observed
  amounts without extrapolation. `Failed` estimates remain unavailable, not zero.
- For invoice comparisons, use **Estimated Billable Operations Before**, not
  raw I/O counts or the post-change estimate. This is not a full invoice reconciliation.
- Open in Excel with recalculation enabled for recommendation savings selectors;
  Python does not evaluate workbook formulas.

Exit code **0** means all selected disks are Complete, or none matched.
Code **1** means assessments are incomplete or recommendation collection failed;
review the saved workbook. Invalid arguments return **2**. Fatal collection,
authentication, pricing or workbook errors are reported as failures.

## Azure login and caching

Use `az login` with `--credential-source azure-cli` (default), or
`Connect-AzAccount` with `--credential-source azure-powershell`. PowerShell needs
a saved Az context visible to a new process. Supply `--tenant-id "<tenant-uuid>"`
or let the helper resolve, log and pin the selected source's default tenant.
No automatic login, context switching or source fallback occurs.
The same credential and concurrency-safe token cache are reused during a run;
the workbook records the resolved source and tenant.
If token acquisition is slow, increase `--auth-process-timeout`; a timeout alone
does not prove the login expired. Increase `--metrics-read-timeout` for slow
Monitor responses. Unresolved API errors are reported, not treated as zero activity.

`--cache-dir` reuses parsed local exports between runs. Azure inventory, metrics,
entity mapping and current public prices are always collected live.

## Limitations

- Monitor-derived transaction counts are **estimates, not invoiced quantities**.
  I/Os above 256 KiB may represent multiple billing transactions. The optional
  size assumption is a scenario, not a verified correction of metric semantics.
- Without usage details, current disk configuration is assumed throughout the
  period. Deleted disks and historical changes are not reconstructed.
- Missing hours and hourly averages do not establish complete minute-level
  coverage or exact billing. Review coverage and zero-activity assumptions below.
- Prices are current public rates or the supplied customer snapshot, not
  necessarily the rates charged during the historical assessment period.
- Business entities reflect the current hierarchy, not historical organization.

## Optional Premium SSD financial recommendations

Enable `--recommend-premium` to compare keeping Standard SSD with Premium SSD
and Premium SSD v2. These are **financial candidates, not migration approval**.

- Candidates require a positive transaction-cost impact, Complete assessment
  covering the full requested period, and usable current disk/attachment evidence.
  The disk must have existed at period start and have a single VM/VMSS owner.
  Attached or recently Reserved disks can qualify; Reserved candidates assume
  the workload resumes. Review exclusions in `Recommendation Diagnostics`.
- OS disks support v1 candidates only; data disks can support v1/v2. Capacity is
  not reduced below the current provisioned size. Region, redundancy and required
  baseline performance are preserved; burst-performance equivalence is not verified.
- v2 requires LRS data disks. Enabled host caching produces a conditional
  disable-caching/workload-validation proposal, not an automatic compatibility approval.
- Standard cost includes current capacity pricing plus estimated transactions.
  Premium comparisons include provisioned capacity and applicable performance charges.
  Public comparisons apply `--discount` to all components.
- With a customer pricesheet, recommendations are **customer-only**: missing
  component prices and disks using public transaction-price fallback are excluded.
- Availability checks use one reference subscription. Confirm availability,
  VM limits, zone/security compatibility, Backup/Site Recovery, quota and capacity
  in the target subscription before migration. Migration downtime and transition
  costs are not included.

**Reading the savings.** Candidates are selected for positive savings **after**
the cap change. The **Show Savings** selector switches displayed savings between
Before and After; it does not change candidates, and Before savings can be negative.
The v1-only and best-of-v1/v2 cards are alternatives, not amounts to add together.
Monthly equivalents use `period savings * 730 / assessed hours`.
Expand grouped detail columns to inspect configurations, comparisons and caveats.

## Historical inventory and optional usage gate

`--usage-details` establishes daily historical capacity tiers and redundancy.
Without `--skip-unimpacted-from-usage`, Monitor remains the activity source.
On days with multiple configurations or disk types, Standard SSD caps apply for
the whole day using the highest applicable hourly caps; this is an approximation.

With `--skip-unimpacted-from-usage`, metrics are skipped only when **every**
established Standard SSD billing day has an unambiguous configuration and
nonnegative billed transactions **strictly below the old hourly cap**, not
24 times that cap. Negative adjustments and same-day configuration/type changes
prevent skipping.

Missing transaction rows count as zero only on established Standard SSD billing
days. The export is assumed complete; missing files cannot be inferred.
Qualifying disks retain billed quantities, show zero impact and
**Quantity Source = Usage details**. This shortcut is not proof that Monitor
and billing quantities are equivalent.

## Pricing

Public transaction prices match each disk's **region and LRS/ZRS redundancy** in
the selected currency. Prices are current at lookup time. Missing or conflicting
public prices fail explicitly rather than using a global or zero rate.
Non-USD retail prices are budget references.

With `--pricesheet`, transaction pricing uses **UnitPrice** and its currency,
not BasePrice or MarketPrice. Multiple customer prices for a meter are compared
after unit normalization; the highest is used with a warning. Missing usable
customer rates fall back to public prices **in the same currency**, and the
fallback is identified in the workbook. Rows missing a price, unit or currency
are ignored with warnings and can trigger fallback. Malformed prices or failure
to establish one unambiguous pricing currency stop the run; no currency
conversion is guessed.

The Retail API is still needed with a customer pricesheet to identify transaction
meters. Neither `--discount` nor an explicit `--retail-currency` can be combined
with `--pricesheet`.

## Inactive disks and missing metrics

By default, Unattached, Reserved or ActiveSAS disks are assigned zero activity
when their last ownership change predates the period, or when that timestamp
is missing. A missing timestamp assumes the current state persisted throughout
the period. These rows show **Assumed zero**, not measured coverage.

Use `--query-inactive-disks` to bypass that state-based assumption. It does not
apply with historical usage: those disks never use current inactive-state
inference, so combining it with `--usage-details` is rejected.

A successful query with no read/write values also assumes zero for disks
without historical usage. Empty historical metrics remain unavailable.
Individual missing or unpaired hours remain Partial; API/permission errors
remain Failed. Forcing inactive-disk queries does not disable the successful
empty-response zero assumption.
