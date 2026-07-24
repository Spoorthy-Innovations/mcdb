"""
Import Consolidated_Compliance_Report Excel into SQLite.

Usage:
  python scripts/import_compliance_xlsx.py [path-to-xlsx]
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_XLSX = Path(
    r"C:\Users\Vasavya\OneDrive - ILENSYS TECHNOLOGIES PVT. LTD"
    r"\Project\Master Component DB – Data Automation"
    r"\Consolidated_Compliance_Report_23july2026.xlsx"
)
DB_PATH = ROOT / "data" / "compliance.db"
SCHEMA_PATH = ROOT / "data" / "compliance_schema.sql"

COLUMNS = [
    "customer_name",
    "manufacturer_name",
    "manufacturer_partnumber",
    "manufacturer_description",
    "lifecycle_status",
    "stock_position",
    "supply_leadtime",
    "rohs3_status",
    "reach_svhc_status",
    "ca_prop_65_status",
    "tsca_status",
    "pfas_status",
    "singapore_nea_status",
    "canada_pfas_status",
]


def cell(v):
    if v is None:
        return None
    if isinstance(v, float) and v == int(v):
        return str(int(v))
    return str(v).strip() if isinstance(v, str) else str(v)


def main() -> None:
    xlsx = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_XLSX
    if not xlsx.exists():
        raise SystemExit(f"Excel not found: {xlsx}")

    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    schema_sql = SCHEMA_PATH.read_text(encoding="utf-8")

    if DB_PATH.exists():
        DB_PATH.unlink()

    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(schema_sql)

    insert_sql = (
        f"INSERT INTO consolidated_compliance ({','.join(COLUMNS)}) "
        f"VALUES ({','.join('?' for _ in COLUMNS)})"
    )

    wb = load_workbook(xlsx, read_only=True, data_only=True)
    ws = wb[wb.sheetnames[0]]
    rows = ws.iter_rows(values_only=True)
    header = [str(h).strip() if h is not None else "" for h in next(rows)]
    if header != COLUMNS:
        raise SystemExit(f"Unexpected header: {header}")

    batch: list[tuple] = []
    total = 0
    for r in rows:
        if r is None or all(c is None or str(c).strip() == "" for c in r):
            continue
        vals = [cell(r[i]) if i < len(r) else None for i in range(len(COLUMNS))]
        batch.append(tuple(vals))
        if len(batch) >= 2000:
            conn.executemany(insert_sql, batch)
            total += len(batch)
            batch.clear()
    if batch:
        conn.executemany(insert_sql, batch)
        total += len(batch)

    conn.commit()
    wb.close()
    count = conn.execute("SELECT COUNT(*) FROM consolidated_compliance").fetchone()[0]
    conn.close()
    print(f"Imported {count} rows into {DB_PATH}")


if __name__ == "__main__":
    main()
