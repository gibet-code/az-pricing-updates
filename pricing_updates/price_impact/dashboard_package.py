"""Append an experimental HTML chart sheet without round-tripping existing sheets."""

from __future__ import annotations

import json
import math
import os
import re
from html import escape
from itertools import chain
from numbers import Real
from pathlib import Path
from tempfile import NamedTemporaryFile
from xml.dom import minidom
from zipfile import ZIP_DEFLATED, ZipFile

import pandas as pd
from openpyxl.utils import get_column_letter

SHEET_NAME = "Impact Explorer"
DATA_SHEET_NAME = "Impact Explorer Data"
MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PACKAGE_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
CX_NS = "http://schemas.microsoft.com/office/drawing/2014/chartex"
DRAWING_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
CHART_NS = "http://schemas.openxmlformats.org/drawingml/2006/chart"
STEM = "impactExplorer"
BINDING_MAX_ROWS = 2000


def _append_element(
    parent: minidom.Element, name: str, attributes: dict[str, str],
) -> minidom.Element:
    document = parent.ownerDocument
    tag = f"{parent.prefix}:{name}" if parent.prefix else name
    element = document.createElementNS(parent.namespaceURI, tag)
    for key, value in attributes.items():
        element.setAttribute(key, value)
    parent.appendChild(element)
    return element


def _drawing_xml(title: str = SHEET_NAME) -> str:
    def frame(namespace: str, prefix: str, relationship: str) -> str:
        return (
            '<xdr:graphicFrame macro=""><xdr:nvGraphicFramePr>'
            f'<xdr:cNvPr id="2" name="{escape(title, quote=True)}"/><xdr:cNvGraphicFramePr/>'
            '</xdr:nvGraphicFramePr><xdr:xfrm><a:off x="0" y="0"/>'
            '<a:ext cx="0" cy="0"/></xdr:xfrm><a:graphic>'
            f'<a:graphicData uri="{namespace}"><{prefix}:chart '
            f'xmlns:{prefix}="{namespace}" xmlns:r="{REL_NS}" r:id="{relationship}"/>'
            '</a:graphicData></a:graphic></xdr:graphicFrame>'
        )

    return (
        '<xdr:wsDr xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/'
        f'spreadsheetDrawing" xmlns:a="{DRAWING_NS}"><xdr:absoluteAnchor>'
        '<xdr:pos x="0" y="0"/><xdr:ext cx="13935205" cy="9107466"/>'
        '<mc:AlternateContent xmlns:mc="http://schemas.openxmlformats.org/'
        'markup-compatibility/2006"><mc:Choice '
        'xmlns:cx7="http://schemas.microsoft.com/office/drawing/2016/5/13/chartex" '
        'Requires="cx7">'
        + frame(CX_NS, "cx", "rId1")
        + '</mc:Choice><mc:Fallback>'
        + frame(CHART_NS, "c", "rId2")
        + '</mc:Fallback></mc:AlternateContent><xdr:clientData/>'
        '</xdr:absoluteAnchor></xdr:wsDr>'
    )


def _relationships(entries: list[tuple[str, str, str]]) -> str:
    return (
        f'<Relationships xmlns="{PACKAGE_REL_NS}">'
        + "".join(
            f'<Relationship Id="{identifier}" Type="{kind}" Target="{target}"/>'
            for identifier, kind, target in entries
        )
        + "</Relationships>"
    )


def _write_data_sheet(archive: ZipFile, data: pd.DataFrame, stem: str = STEM) -> None:
    last_column = get_column_letter(len(data.columns))
    with archive.open(f"xl/worksheets/{stem}.xml", "w") as stream:
        stream.write((
            f'<worksheet xmlns="{MAIN_NS}"><dimension ref="A1:{last_column}{len(data)+1}"/>'
            '<sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" '
            'activePane="bottomLeft" state="frozen"/></sheetView></sheetViews><sheetData>'
        ).encode())
        for row_number, values in enumerate(
            chain([tuple(data.columns)], data.itertuples(index=False, name=None)), start=1,
        ):
            cells = []
            for column, value in enumerate(values, start=1):
                if value is None or pd.isna(value):
                    continue
                reference = f"{get_column_letter(column)}{row_number}"
                if isinstance(value, bool):
                    cells.append(f'<c r="{reference}" t="b"><v>{int(value)}</v></c>')
                elif isinstance(value, Real):
                    if not math.isfinite(float(value)):
                        raise ValueError(f"Non-finite dashboard value at {reference}.")
                    cells.append(f'<c r="{reference}"><v>{float(value)}</v></c>')
                else:
                    cells.append(
                        f'<c r="{reference}" t="inlineStr"><is><t xml:space="preserve">'
                        f'{escape(str(value))}</t></is></c>'
                    )
            stream.write(
                (f'<row r="{row_number}">' + "".join(cells) + "</row>").encode()
            )
        stream.write((
            f'</sheetData><autoFilter ref="A1:{last_column}{len(data)+1}"/></worksheet>'
        ).encode())


def add_dashboard(
    workbook_path: Path,
    data: pd.DataFrame,
    *,
    pricing_currency: str,
    fiscal_year_start_month: int,
) -> None:
    """Append the observed Excel HTML-dashboard format; preserve existing ZIP parts."""
    if data.empty or len(data) > 1_048_575:
        raise ValueError("Impact Explorer requires 1 to 1,048,575 data rows.")
    if not 1 <= fiscal_year_start_month <= 12:
        raise ValueError("Fiscal year start month must be between 1 and 12.")
    html = Path(__file__).with_name("dashboard.html").read_text(encoding="utf-8")
    add_html_dashboard(
        workbook_path, data,
        html=html.replace("__IMPACT_EXPLORER_CONFIG__", "__DASHBOARD_CONFIG__"),
        config={"currency": pricing_currency, "fiscalStartMonth": fiscal_year_start_month},
        sheet_name=SHEET_NAME, data_sheet_name=DATA_SHEET_NAME, stem=STEM,
    )


def add_html_dashboard(
    workbook_path: Path,
    data: pd.DataFrame,
    *,
    html: str,
    config: dict[str, object],
    sheet_name: str,
    data_sheet_name: str,
    stem: str,
) -> None:
    """Append an embedded dashboard and chunked snapshot, preserving existing ZIP parts."""
    if len(data) > 1_048_575 or not len(data.columns):
        raise ValueError(f"{sheet_name} requires columns and at most 1,048,575 data rows.")
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9]*", stem):
        raise ValueError("Dashboard package stem must be alphanumeric.")
    SHEET_NAME, DATA_SHEET_NAME, STEM = sheet_name, data_sheet_name, stem
    chunks = [
        (start, min(start + BINDING_MAX_ROWS - 1, len(data) + 1))
        for start in range(1, len(data) + 2, BINDING_MAX_ROWS)
    ]
    bindings = [
        {"key": f"projection{index}", "rows": end - start + 1}
        for index, (start, end) in enumerate(chunks)
    ]
    serialized_config = json.dumps({
        **config,
        "bindings": bindings,
        "dataRows": len(data),
    }).replace("<", "\\u003c")
    html = html.replace("__DASHBOARD_CONFIG__", serialized_config)
    temporary_path: Path | None = None
    try:
        with ZipFile(workbook_path) as source:
            workbook = minidom.parseString(source.read("xl/workbook.xml"))
            workbook.documentElement.setAttribute("xmlns:r", REL_NS)
            sheets = workbook.getElementsByTagNameNS(MAIN_NS, "sheets")[0]
            existing = sheets.getElementsByTagNameNS(MAIN_NS, "sheet")
            if any(s.getAttribute("name") in (SHEET_NAME, DATA_SHEET_NAME) for s in existing):
                article = "an" if SHEET_NAME[0].lower() in "aeiou" else "a"
                raise ValueError(f"This workbook already contains {article} {SHEET_NAME}.")
            if any(STEM in name for name in source.namelist()):
                raise ValueError(f"Workbook already contains {SHEET_NAME} package parts.")
            sheet_id = max(int(s.getAttribute("sheetId")) for s in existing) + 1
            defined = workbook.getElementsByTagNameNS(MAIN_NS, "definedNames")
            if defined:
                names = defined[0]
            else:
                names = _append_element(workbook.documentElement, "definedNames", {})
                next_node = sheets.nextSibling
                if next_node is not None:
                    workbook.documentElement.insertBefore(names, next_node)
            existing_names = {
                n.getAttribute("name") for n in names.getElementsByTagNameNS(
                    MAIN_NS, "definedName",
                )
            }
            number = 1
            while any(
                f"_xlchart.v{number}.{index}" in existing_names
                for index in range(len(chunks))
            ):
                number += 1
            for index, (start, end) in enumerate(chunks):
                name = _append_element(
                    names, "definedName",
                    {"name": f"_xlchart.v{number}.{index}", "hidden": "1"},
                )
                name.appendChild(workbook.createTextNode(
                    f"'{DATA_SHEET_NAME}'!$A${start}:"
                    f"${get_column_letter(len(data.columns))}${end}"
                ))
            rels = minidom.parseString(source.read("xl/_rels/workbook.xml.rels"))
            rel_ids = {
                r.getAttribute("Id") for r in rels.documentElement.childNodes
                if isinstance(r, minidom.Element)
            }
            for offset, (title, kind) in enumerate((
                (SHEET_NAME, "chartsheet"), (DATA_SHEET_NAME, "worksheet"),
            )):
                rel_id = f"rId{STEM[0].upper() + STEM[1:]}{offset}"
                if rel_id in rel_ids:
                    raise ValueError(f"{SHEET_NAME} relationship ID already exists.")
                sheet = _append_element(
                    sheets, "sheet", {"name": title, "sheetId": str(sheet_id + offset)},
                )
                sheet.setAttributeNS(REL_NS, "r:id", rel_id)
                _append_element(rels.documentElement, "Relationship", {
                    "Id": rel_id, "Type": f"{REL_NS}/{kind}",
                    "Target": f"{kind}s/{STEM}.xml",
                })
            content_types = minidom.parseString(source.read("[Content_Types].xml"))
            for path, content_type in (
                (f"/xl/chartsheets/{STEM}.xml", "spreadsheetml.chartsheet"),
                (f"/xl/worksheets/{STEM}.xml", "spreadsheetml.worksheet"),
                (f"/xl/drawings/{STEM}.xml", "drawing"),
                (f"/xl/charts/{STEM}Fallback.xml", "drawingml.chart"),
            ):
                _append_element(content_types.documentElement, "Override", {
                    "PartName": path,
                    "ContentType": f"application/vnd.openxmlformats-officedocument.{content_type}+xml",
                })
            _append_element(content_types.documentElement, "Override", {
                "PartName": f"/xl/charts/{STEM}.xml",
                "ContentType": "application/vnd.ms-office.chartex+xml",
            })
            changed = {
                "xl/workbook.xml": workbook.toxml(encoding="utf-8"),
                "xl/_rels/workbook.xml.rels": rels.toxml(encoding="utf-8"),
                "[Content_Types].xml": content_types.toxml(encoding="utf-8"),
            }
            parts = {
                f"xl/chartsheets/{STEM}.xml": (
                    f'<chartsheet xmlns="{MAIN_NS}" xmlns:r="{REL_NS}">'
                    '<sheetViews><sheetView workbookViewId="0"/></sheetViews>'
                    '<pageMargins left="0.7" right="0.7" top="0.75" bottom="0.75" '
                    'header="0.3" footer="0.3"/>'
                    '<drawing r:id="rId1"/></chartsheet>'
                ),
                f"xl/chartsheets/_rels/{STEM}.xml.rels": _relationships([
                    ("rId1", f"{REL_NS}/drawing", f"../drawings/{STEM}.xml"),
                ]),
                f"xl/drawings/{STEM}.xml": _drawing_xml(SHEET_NAME),
                f"xl/drawings/_rels/{STEM}.xml.rels": _relationships([
                    ("rId1", "http://schemas.microsoft.com/office/2014/relationships/chartEx",
                     f"../charts/{STEM}.xml"),
                    ("rId2", f"{REL_NS}/chart", f"../charts/{STEM}Fallback.xml"),
                ]),
                f"xl/charts/{STEM}.xml": (
                    f'<cx:chartSpace xmlns:cx="{CX_NS}" xmlns:a="{DRAWING_NS}" '
                    f'xmlns:r="{REL_NS}" version="1.1"><cx:chartData>'
                    + "".join(
                        f'<cx:data id="{index}"><cx:strDim type="cat">'
                        f'<cx:f>_xlchart.v{number}.{index}</cx:f></cx:strDim></cx:data>'
                        for index in range(len(chunks))
                    )
                    + '</cx:chartData><cx:dashboard entrypoint="index"><cx:bindings>'
                    + "".join(
                        f'<cx:binding name="{binding["key"]}" id="{index}" type="cat"/>'
                        for index, binding in enumerate(bindings)
                    )
                    + '</cx:bindings><cx:artifacts><cx:artifact name="index" type="html">'
                    f'{escape(html)}</cx:artifact></cx:artifacts></cx:dashboard></cx:chartSpace>'
                ),
                f"xl/charts/{STEM}Fallback.xml": (
                    f'<c:chartSpace xmlns:c="{CHART_NS}" xmlns:a="{DRAWING_NS}">'
                    '<c:chart><c:title><c:tx><c:rich><a:bodyPr/><a:lstStyle/><a:p>'
                    f'<a:r><a:t>{escape(SHEET_NAME)} requires a compatible Excel version. '
                    f'Source data is available in {escape(DATA_SHEET_NAME)}.</a:t></a:r>'
                    '</a:p></c:rich></c:tx></c:title><c:plotArea><c:layout/>'
                    '<c:pieChart><c:varyColors val="1"/></c:pieChart>'
                    '</c:plotArea><c:plotVisOnly val="1"/></c:chart></c:chartSpace>'
                ),
            }
            with NamedTemporaryFile(
                dir=workbook_path.parent, suffix=".xlsx", delete=False,
            ) as temporary:
                temporary_path = Path(temporary.name)
            with ZipFile(temporary_path, "w", compression=ZIP_DEFLATED) as target:
                for entry in source.infolist():
                    target.writestr(
                        entry, changed.get(entry.filename, source.read(entry.filename)),
                    )
                for path, content in parts.items():
                    target.writestr(path, content.encode("utf-8"))
                _write_data_sheet(target, data, STEM)
        os.replace(temporary_path, workbook_path)
    finally:
        if temporary_path is not None and temporary_path.exists():
            temporary_path.unlink()
