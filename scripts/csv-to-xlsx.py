#!/usr/bin/env python3
"""Convert CSV exports to XLSX with auto-fit column widths for Excel/WPS."""

import csv
import unicodedata

from argparse import ArgumentParser
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment
from openpyxl.utils import get_column_letter


MIN_WIDTH = 8
MAX_WIDTH = 60


def display_width(text):
    """Approximate Excel column width; CJK and fullwidth characters take two cells."""
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in text)


def auto_fit(ws, rows):
    widths = {}
    for row in rows:
        for idx, value in enumerate(row, 1):
            for line in str(value).splitlines() or [""]:
                widths[idx] = max(widths.get(idx, 0), display_width(line))
    for idx, width in widths.items():
        ws.column_dimensions[get_column_letter(idx)].width = max(MIN_WIDTH, min(width + 2, MAX_WIDTH))


def convert(csv_path):
    csv_path = Path(csv_path)
    with csv_path.open(encoding="utf-8-sig", newline="") as f:
        rows = list(csv.reader(f))

    wb = Workbook()
    ws = wb.active
    ws.title = "Stars"
    for row in rows:
        ws.append(row)
    wrap = Alignment(wrap_text=True, vertical="top")
    for row in ws.iter_rows():
        for cell in row:
            cell.alignment = wrap
    auto_fit(ws, rows)

    xlsx_path = csv_path.with_suffix(".xlsx")
    wb.save(xlsx_path)
    print(f"wrote {xlsx_path} ({len(rows)} rows)")
    return xlsx_path


def main():
    parser = ArgumentParser(description="convert star CSV files to XLSX with auto-fit column widths")
    parser.add_argument("files", nargs="+", help="CSV files to convert")
    args = parser.parse_args()
    for path in args.files:
        if not path.endswith(".csv"):
            continue
        convert(path)


if __name__ == "__main__":
    main()
