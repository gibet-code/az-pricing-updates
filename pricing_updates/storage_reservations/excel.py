"""A macro-free workbook with a global selector and precomputed strategy views."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pandas as pd
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation
from openpyxl.worksheet.table import Table, TableStyleInfo
from openpyxl.worksheet.worksheet import Worksheet
from openpyxl.workbook.properties import CalcProperties

from pricing_updates.storage_reservations.data import Prepared
from pricing_updates.storage_reservations.recommendations import Results, VIEW_NAMES


RECO_HEADERS = (
    "Pool", "Product", "Scope", "Billing account", "Billing profile",
    "Pricing context", "Currency", "Region", "Tier / disk", "Redundancy",
    "Capacity unit", "Strategy", "Horizon (months)", "Actual term (months)",
    "Monthly baseline PAYG", "Active monthly total", "Active monthly savings",
    "Monthly savings Before (same plan)", "Monthly increase avoided (same plan)",
    "Monthly savings After (same plan)",
    "Monthly RI commitment", "Active monthly overflow PAYG",
    "Post-expiry full PAYG monthly", "Post-expiry months",
    "Reserved capacity", "Average demand",
    "Average unused", "Utilization", "Protection through", "Meter IDs",
)
SUMMARY_TOTALS_ROW = 19


def _literal(ws: Worksheet, row: int, column: int, value: object) -> None:
    if isinstance(value, str) and len(value) > 32767:
        raise ValueError(f"{ws.title}!{get_column_letter(column)}{row} exceeds Excel's cell text limit.")
    cell = ws.cell(row, column, value)
    if isinstance(value, str):
        cell.data_type = "s"
    elif isinstance(value, float):
        cell.number_format = "#,##0.00;[Red](#,##0.00)"


def _headers(rows: list[dict[str, object]], default: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(key for row in rows for key in row)) or default


def _metadata_card(
    ws: Worksheet, title: str, rows: list[tuple[str, object]], column: int,
) -> None:
    start = 8
    ws.merge_cells(start_row=start, start_column=column, end_row=start, end_column=column + 2)
    _literal(ws, start, column, title)
    ws.cell(start, column).font = Font(bold=True, size=12, color="17365D")
    for offset, heading in enumerate(("Field", "Value")):
        _literal(ws, start + 1, column + offset, heading)
        ws.cell(start + 1, column + offset).font = Font(bold=True, color="FFFFFF")
        ws.cell(start + 1, column + offset).fill = PatternFill("solid", fgColor="17365D")
    ws.merge_cells(start_row=start + 1, start_column=column + 1, end_row=start + 1, end_column=column + 2)
    for row_number, (label, value) in enumerate(rows, start + 2):
        _literal(ws, row_number, column, label)
        ws.merge_cells(start_row=row_number, start_column=column + 1, end_row=row_number, end_column=column + 2)
        _literal(ws, row_number, column + 1, value)
        for index in (column, column + 1):
            ws.cell(row_number, index).alignment = Alignment(wrap_text=False, shrink_to_fit=True, vertical="center")
        ws.row_dimensions[row_number].height = 18


def _date_text(value: object) -> str:
    return "N/A" if value is None or pd.isna(value) else pd.Timestamp(value).date().isoformat()


def _source_files(files: list[str] | None) -> str:
    names = [Path(path).name for path in files or []]
    return ("; ".join(names[:3]) + (f" (+{len(names) - 3} more)" if len(names) > 3 else "")) or "N/A"


def _table(
    ws: Worksheet, rows: list[dict[str, object]], headers: tuple[str, ...],
    *, start: int = 1, name: str | None = None,
) -> None:
    if start + len(rows) > 1048576 or len(headers) > 16384:
        raise ValueError(f"{ws.title} exceeds Excel worksheet limits.")
    for column, header in enumerate(headers, 1):
        _literal(ws, start, column, header)
        ws.cell(start, column).font = Font(bold=True, color="FFFFFF")
        ws.cell(start, column).fill = PatternFill("solid", fgColor="17365D")
        ws.column_dimensions[get_column_letter(column)].width = min(42, max(14, len(header) + 2))
    for row_number, row in enumerate(rows, start + 1):
        for column, header in enumerate(headers, 1):
            _literal(ws, row_number, column, row.get(header))
            if header == "Utilization":
                ws.cell(row_number, column).number_format = "0.0%"
    end = max(start, start + len(rows))
    reference = f"A{start}:{get_column_letter(len(headers))}{end}"
    if name and rows:
        table = Table(displayName=name, ref=reference)
        table.tableStyleInfo = TableStyleInfo(name="TableStyleMedium2", showRowStripes=True)
        ws.add_table(table)
    else:
        ws.auto_filter.ref = reference
    ws.freeze_panes = f"C{start + 1}"


def _range(sheet: str, column: str, rows: int) -> str:
    return f"'{sheet}'!${column}$2:${column}${max(2, rows + 1)}"


def _view_sum(results: Results, name: str, field: str, currency_row: int) -> str:
    column = get_column_letter(RECO_HEADERS.index(field) + 1)
    currency_column = get_column_letter(RECO_HEADERS.index("Currency") + 1)
    count = len(results.views[name])
    return f"SUMIFS({_range('_' + name, column, count)},{_range('_' + name, currency_column, count)},$A{currency_row})"


def write_report(prepared: Prepared, results: Results, output: str | Path, *, initial_horizon: str = "3y") -> Path:
    if initial_horizon not in {"1y", "3y"}:
        raise ValueError("initial_horizon must be 1y or 3y.")
    workbook = Workbook()
    summary = workbook.active
    summary.title = "Summary"
    summary["A1"] = "Storage reservation recommendations"
    summary["A1"].font = Font(size=18, bold=True)
    summary["A3"] = "Planning horizon"
    summary["B3"] = "1 year" if initial_horizon == "1y" else "Up to 3 years"
    summary["B3"].fill = PatternFill("solid", fgColor="FFF2CC")
    selector = DataValidation(type="list", formula1='"1 year,Up to 3 years"', allow_blank=False)
    selector.errorTitle = "Choose a planning horizon"
    selector.error = "Select 1 year or Up to 3 years."
    selector.showErrorMessage = True
    selector.errorStyle = "stop"
    summary.add_data_validation(selector)
    selector.add("B3")
    summary["A5"] = "Profitable Before"
    summary["B5"] = f'=IF($B$3="1 year",{len(results.views["Before12"])},{len(results.views["Before36"])})'
    summary["D5"] = "Profitable After"
    summary["E5"] = f'=IF($B$3="1 year",{len(results.views["After12"])},{len(results.views["After36"])})'
    summary["A6"] = "36-month horizon: compare 3Y RI vs 1Y RI + 24 months full PAYG. No renewal."
    summary.merge_cells("A7:I7")
    summary["A7"] = "Assumption: observed cost/quantity stays fixed as PAYG volume falls. Lost volume discounts could raise actual PAYG cost and reduce savings."
    summary["A7"].alignment = Alignment(wrap_text=True, vertical="top")
    summary.row_dimensions[7].height = 30
    visible = {scenario: workbook.create_sheet(f"Recos {scenario}") for scenario in ("Before", "After")}
    details = workbook.create_sheet("Details")
    diagnostics = workbook.create_sheet("Diagnostics")
    inputs = workbook.create_sheet("Inputs")
    for name in VIEW_NAMES:
        sheet = workbook.create_sheet(f"_{name}")
        _table(sheet, results.views[name], RECO_HEADERS)
        sheet.sheet_state = "hidden"
    for scenario, ws in visible.items():
        short = results.views[f"{scenario}12"]
        long = results.views[f"{scenario}36"]
        count = max(len(short), len(long))
        ws["A1"] = f"Profitable recommendations - {scenario}"
        ws["A2"] = "Monthly impact while reserved, sorted by monthly savings descending. Term selection uses full-horizon cost; totals are in Details."
        ws["A3"] = "Recommendation count"
        count_reference = f"Summary!${'B' if scenario == 'Before' else 'E'}$5"
        ws["B3"] = f"={count_reference}"
        ws["D3"] = f'=IF({count_reference}=0,"No profitable recommendations for this horizon","")'
        _table(ws, [], RECO_HEADERS, start=4)
        last_column = get_column_letter(len(RECO_HEADERS))
        source_short = f"'_{scenario}12'!$A$2:${last_column}${max(2, len(short) + 1)}"
        source_long = f"'_{scenario}36'!$A$2:${last_column}${max(2, len(long) + 1)}"
        for row in range(5, count + 5):
            for column, header in enumerate(RECO_HEADERS, 1):
                index = (
                    f'IF(Summary!$B$3="1 year",INDEX({source_short},ROW()-4,COLUMN()),'
                    f'INDEX({source_long},ROW()-4,COLUMN()))'
                )
                ws.cell(row, column, f'=IF(ROW()-4<={count_reference},IF({index}="","",{index}),"")')
                ws.cell(row, column).number_format = "0.0%" if header == "Utilization" else "#,##0.00"
        ws.auto_filter.ref = f"A4:{last_column}{max(4, count + 4)}"
    detail_headers = ("Selected Before", "Selected After") + _headers(results.details, ("Pool", "Reason"))
    _table(details, results.details, detail_headers, name="StorageReservationDetails")
    for scenario in ("Before", "After"):
        short_col = get_column_letter(detail_headers.index(f"{scenario}12 status") + 1) if f"{scenario}12 status" in detail_headers else None
        long_col = get_column_letter(detail_headers.index(f"{scenario}36 status") + 1) if f"{scenario}36 status" in detail_headers else None
        if short_col and long_col:
            for row in range(2, len(results.details) + 2):
                details.cell(row, 1 if scenario == "Before" else 2, f'=IF(Summary!$B$3="1 year",{short_col}{row},{long_col}{row})')
    diagnostic_rows = [
        {**row, **({"Pool": results.pool_ids.get(str(row["Pool"]), row["Pool"])} if "Pool" in row else {})}
        for row in prepared.diagnostics
    ]
    _table(diagnostics, diagnostic_rows, _headers(diagnostic_rows, ("Status", "Reason")), name="StorageReservationDiagnostics")
    input_rows = [{"Input / assumption": key, "Value": value} for key, value in prepared.inputs.items()]
    input_rows.append({"Input / assumption": "Initial planning horizon", "Value": initial_horizon})
    _table(inputs, input_rows, ("Input / assumption", "Value"), name="StorageReservationInputs")
    inputs.column_dimensions["B"].width = 110
    pool_sheet = workbook.create_sheet("_Pools")
    pool_headers = _headers(results.pool_baselines, ("Currency", "Evaluated12", "Evaluated36", "Before monthly PAYG", "After monthly PAYG"))
    _table(pool_sheet, results.pool_baselines, pool_headers)
    pool_sheet.sheet_state = "hidden"
    currencies = sorted({str(row["Currency"]) for row in results.pool_baselines})
    usage_metadata = prepared.usage_metadata
    price_metadata = prepared.pricesheet_metadata
    _metadata_card(summary, "Usage Metadata", [
        ("Pricing Currency", "; ".join(currencies) or "N/A"),
        ("Contract Type", usage_metadata.contract_type.upper() if usage_metadata and usage_metadata.contract_type else "N/A"),
        ("Price Protection", "Enabled" if prepared.inputs.get("Price protection") else "Disabled"),
        ("Usage Start", _date_text(usage_metadata.usage_start_date if usage_metadata else None)),
        ("Usage End", _date_text(usage_metadata.usage_end_date if usage_metadata else None)),
        ("Source Files", _source_files(usage_metadata.source_files if usage_metadata else None)),
        ("Source File Count", len(usage_metadata.source_files) if usage_metadata and usage_metadata.source_files is not None else "N/A"),
        ("PAYG Price Basis", "Observed cost / quantity (fixed)"),
    ], column=1)
    _metadata_card(summary, "Pricesheet Metadata", [
        ("Contract Type", price_metadata.contract_type.upper() if price_metadata and price_metadata.contract_type else "N/A"),
        ("Effective Start", _date_text(price_metadata.effective_start_date if price_metadata else None)),
        ("Effective End", _date_text(price_metadata.effective_end_date if price_metadata else None)),
        ("Source Files", _source_files(price_metadata.source_files if price_metadata else None)),
        ("Source File Count", len(price_metadata.source_files) if price_metadata and price_metadata.source_files is not None else "N/A"),
    ], column=4)
    summary_headers = (
        "Currency", "Monthly baseline Before", "Active monthly target Before", "Active monthly savings Before",
        "Monthly baseline After", "Active monthly target After", "Active monthly savings After",
        "Monthly Before savings of After plan", "Monthly increase avoided by After plan",
    )
    _table(summary, [{"Currency": currency} for currency in currencies], summary_headers, start=SUMMARY_TOTALS_ROW)
    for row in range(SUMMARY_TOTALS_ROW + 1, SUMMARY_TOTALS_ROW + 1 + len(currencies)):
        for scenario, baseline_col, target_col, saving_col in (("Before", "B", "C", "D"), ("After", "E", "F", "G")):
            payg = get_column_letter(pool_headers.index(f"{scenario} monthly PAYG") + 1)
            currency_col = get_column_letter(pool_headers.index("Currency") + 1)
            expressions = []
            for horizon in (12, 36):
                eligible = get_column_letter(pool_headers.index(f"Evaluated{horizon}") + 1)
                count = len(results.pool_baselines)
                expressions.append(
                    f'SUMIFS({_range("_Pools", payg, count)},'
                    f'{_range("_Pools", currency_col, count)},$A{row},'
                    f'{_range("_Pools", eligible, count)},TRUE)'
                )
            summary[f"{baseline_col}{row}"] = f'=IF($B$3="1 year",{expressions[0]},{expressions[1]})'
            short_sum = _view_sum(results, f"{scenario}12", "Active monthly savings", row)
            long_sum = _view_sum(results, f"{scenario}36", "Active monthly savings", row)
            summary[f"{saving_col}{row}"] = f'=IF($B$3="1 year",{short_sum},{long_sum})'
            summary[f"{target_col}{row}"] = f"={baseline_col}{row}-{saving_col}{row}"
        for column, field in (("H", "Monthly savings Before (same plan)"), ("I", "Monthly increase avoided (same plan)")):
            short_sum = _view_sum(results, "After12", field, row)
            long_sum = _view_sum(results, "After36", field, row)
            summary[f"{column}{row}"] = f'=IF($B$3="1 year",{short_sum},{long_sum})'
        for cell in summary[row][1:9]:
            cell.number_format = "#,##0.00"
    notes_row = SUMMARY_TOTALS_ROW + 3 + len(currencies)
    notes = [
        "Summary and recommendation amounts are monthly while each RI is active, not horizon averages. Savings end at the actual term expiry.",
        "Plans are selected by full-horizon cost, then sorted by active monthly savings descending. Horizon totals remain in Details.",
        "Baselines cover evaluated reservable OnDemand capacity only, not the full Storage invoice.",
        "Before and After optimize independently. Same-plan Savings After = Savings Before + Increase avoided.",
        "Full contractual RI commitment includes unused capacity. Overflow and the post-expiry PAYG tail remain payable.",
        "Daily replay / static workload estimate; residual allocation is conservative only within fixed observed PAYG-rate assumptions.",
        "Tiered PAYG pools use observed effective rates without re-tiering. Actual savings may be lower if reduced PAYG volume loses discounts.",
        "Missing/invalid usage costs, RI prices, required protection caps and ambiguous ANF variants are excluded: see Diagnostics.",
        f"Excluded pools: {sum(bool(pool.issues) or not pool.offers for pool in prepared.pools)} of {len(prepared.pools)}. Inspect Details and Diagnostics before purchasing.",
        "Changing the selector updates recommendation lists, KPIs and Details statuses after Excel recalculation.",
    ]
    if prepared.inputs.get("Excluded unmapped subscriptions"):
        notes.append(
            f"Business-entity mapping exclusions: {prepared.inputs['Excluded unmapped subscriptions']} subscription(s), "
            f"{prepared.inputs['Excluded unmapped usage rows']} eligible usage row(s); omitted from recommendations "
            "and financial totals. See Diagnostics for subscription IDs."
        )
    for index, note in enumerate(notes, notes_row):
        _literal(summary, index, 1, note)
    workbook.calculation = CalcProperties(calcId=0, fullCalcOnLoad=True, forceFullCalc=True, calcMode="auto")
    target = Path(output).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{target.stem}-", suffix=".xlsx", dir=target.parent)
    os.close(descriptor)
    try:
        workbook.save(temporary)
        os.replace(temporary, target)
    finally:
        workbook.close()
        if os.path.exists(temporary):
            os.unlink(temporary)
    return target
