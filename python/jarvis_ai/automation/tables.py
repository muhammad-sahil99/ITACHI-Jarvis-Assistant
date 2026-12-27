"""B4: table/list rows to JSON, CSV or a small real XLSX (stdlib only)."""
from __future__ import annotations

import csv
import re
import time
import zipfile
from pathlib import Path
from typing import Any, Iterable
from xml.sax.saxutils import escape

MAX_ROWS = 1000
MAX_COLS = 50
MAX_CELL = 500


def validate_rows(rows: Iterable[Iterable[Any]], max_rows: int = MAX_ROWS, max_cols: int = MAX_COLS) -> list[list[str]]:
    out: list[list[str]] = []
    for row in rows:
        if not isinstance(row, (list, tuple)):
            raise ValueError("A table row must be a list of cells.")
        if len(out) >= max_rows:
            raise ValueError(f"The table has more than {max_rows} rows. Extract fewer rows or use pagination.")
        if len(row) > max_cols:
            raise ValueError(f"The table is wider than {max_cols} columns.")
        cells = [" ".join(str(cell if cell is not None else "").split())[:MAX_CELL] for cell in row]
        while cells and cells[-1] == "":
            cells.pop()
        if cells:
            out.append(cells)
    width = max((len(r) for r in out), default=0)
    return [r + [""] * (width - len(r)) for r in out]


def export_dir(home: Path | str) -> Path:
    path = Path(home) / "exports"
    path.mkdir(parents=True, exist_ok=True)
    return path


def export_path(home: Path | str, stem: str, extension: str) -> Path:
    clean = re.sub(r"[^A-Za-z0-9._-]+", "_", str(stem or "export")).strip("._-")[:60] or "export"
    ext = re.sub(r"[^a-z0-9]", "", str(extension or "csv").lower()) or "csv"
    folder = export_dir(home)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    candidate = folder / f"{clean}-{stamp}.{ext}"
    n = 2
    while candidate.exists():
        candidate = folder / f"{clean}-{stamp}-{n}.{ext}"
        n += 1
    return candidate


def write_csv(path: Path | str, rows: list[list[str]]) -> Path:
    target = Path(path)
    with target.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        for row in rows:
            writer.writerow(row)
    return target


def _col_name(index: int) -> str:
    name = ""
    n = index + 1
    while n:
        n, rem = divmod(n - 1, 26)
        name = chr(65 + rem) + name
    return name


def _sheet_xml(rows: list[list[str]]) -> str:
    lines = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>',
    ]
    for r_index, row in enumerate(rows, start=1):
        cells = []
        for c_index, value in enumerate(row):
            text = escape(str(value))
            cells.append(f'<c r="{_col_name(c_index)}{r_index}" t="inlineStr"><is><t xml:space="preserve">{text}</t></is></c>')
        lines.append(f'<row r="{r_index}">{"".join(cells)}</row>')
    lines.append("</sheetData></worksheet>")
    return "".join(lines)


def write_xlsx(path: Path | str, rows: list[list[str]], sheet_name: str = "Data") -> Path:
    """Write a minimal valid .xlsx workbook with one sheet and inline strings."""
    target = Path(path)
    sheet = re.sub(r"[\[\]:*?/\\]", "_", str(sheet_name or "Data"))[:31] or "Data"
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '</Types>'
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        '</Relationships>'
    )
    workbook = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f'<sheets><sheet name="{escape(sheet)}" sheetId="1" r:id="rId1"/></sheets></workbook>'
    )
    wb_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        '</Relationships>'
    )
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", rels)
        zf.writestr("xl/workbook.xml", workbook)
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels)
        zf.writestr("xl/worksheets/sheet1.xml", _sheet_xml(rows))
    return target
