"""The payment policy: deterministic checks on a payment pack.

All arithmetic uses Decimal. The model never computes a number: it reads results from here.
Row numbers are spreadsheet rows (the header is row 1, the first data row is row 2).
"""
from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

TOLERANCE = Decimal("1.00")  # rupees, for every arithmetic comparison
PRICE_TOLERANCE = Decimal("1.02")  # invoice price may be at most 2% above the PO price
MAX_INVOICE_ROWS = 200
MAX_REFERENCE_ROWS = 500
CENT = Decimal("0.01")

DATE_COLUMNS = {"invoices.csv": ["invoice_date"], "goods_receipts.csv": ["received_date"],
                "paid_history.csv": ["invoice_date", "paid_on"]}
FILES = {
    "vendors.csv": ["vendor_id", "vendor_name", "bank_account", "ifsc"],
    "purchase_orders.csv": ["po_number", "vendor_id", "item_code", "qty_ordered", "unit_price", "gst_rate"],
    "goods_receipts.csv": ["grn_number", "po_number", "item_code", "qty_received", "received_date"],
    "paid_history.csv": ["vendor_id", "invoice_number", "invoice_date", "total_amount", "paid_on"],
    "invoices.csv": ["invoice_number", "vendor_id", "invoice_date", "po_number", "item_code", "qty_billed",
                     "unit_price", "taxable_value", "gst_rate", "gst_amount", "total_amount", "bank_account", "ifsc"],
}

ID_COLUMNS = ("vendor_id", "po_number", "item_code")  # matched without regard to case

REASONS = {
    "R1": "MISSING_FIELD",
    "R2": "UNKNOWN_VENDOR_OR_PO",
    "R3": "OVER_RECEIPT",
    "R4": "PRICE_ABOVE_PO",
    "R5": "MATH_ERROR",
    "R6": "DUPLICATE",
    "R7": "POSSIBLE_DUPLICATE",
    "R8": "BANK_CHANGED",
}


class PackError(Exception):
    """The pack cannot be checked at all (missing file or column, bad reference data, too many rows)."""

    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


# ---------------------------------------------------------------- parsing helpers

def normalise_invoice_number(number: str) -> str:
    """INV-0101, inv 101 and INV/101 are the same; INV-1010 is not.

    Upper-case, split into letter runs and digit runs (anything else is a break), drop leading zeros
    from digit runs, join with '-'.
    """
    parts = re.findall(r"[A-Z]+|[0-9]+", number.upper())
    return "-".join(p.lstrip("0") or "0" if p.isdigit() else p for p in parts)


def parse_amount(text: str) -> Decimal | None:
    """A non-negative number. Commas, spaces and a leading ₹ / Rs / INR are allowed. None if invalid."""
    cleaned = re.sub(r"^(₹|RS\.?|INR)", "", text.strip().upper()).replace(",", "").replace(" ", "")
    if not re.fullmatch(r"\d+(\.\d+)?", cleaned):
        return None
    try:
        return Decimal(cleaned)
    except InvalidOperation:  # pragma: no cover - the regex already guarantees a valid number
        return None


def parse_rate(text: str) -> Decimal | None:
    """A GST rate: a number, optionally with % (a spreadsheet cell formatted as a percentage)."""
    return parse_amount(text.strip().removesuffix("%"))


MONTHS = {m: n for n, m in enumerate(["JAN", "FEB", "MAR", "APR", "MAY", "JUN",
                                        "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"], start=1)}


TIME_SUFFIX = r"\s+\d{1,2}:\d{2}(:\d{2})?(\s*[AaPp][Mm])?$"
NUMERIC_YEAR_LAST = r"(\d{1,2})[-/.](\d{1,2})[-/.](\d{4}|\d{2})"


def parse_date(text: str, month_first: bool = False) -> date | None:
    """YYYY-MM-DD (or with / or .), or day first as spreadsheets in India save it: 01-12-2026, 1/12/26,
    01.12.2026, 1-Dec-2026, 1 Dec 26. A time after the date (05/12/2026 10:30) is ignored. None if invalid.
    month_first: the pack was saved by a US-locale spreadsheet (11/20/2026), see month_first_pack()."""
    text = re.sub(TIME_SUFFIX, "", text.strip())
    try:
        if m := re.fullmatch(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", text):
            return date(int(m[1]), int(m[2]), int(m[3]))
        if m := re.fullmatch(NUMERIC_YEAR_LAST, text):
            first, second = int(m[1]), int(m[2])
            return date(_year(m[3]), first, second) if month_first else date(_year(m[3]), second, first)
        if m := re.fullmatch(r"(\d{1,2})[- ]([A-Za-z]{3})[A-Za-z]*[- ,]+(\d{2}|\d{4})", text):
            return date(_year(m[3]), MONTHS[m[2].upper()], int(m[1])) if m[2].upper() in MONTHS else None
    except ValueError:
        return None
    return None


def date_order(values: list[str]) -> str:
    """How one file's dates with the year last are written: "M" month first (a US-locale spreadsheet
    saves 11/20/2026), "D" day first (20/11/2026), "?" when they could be either or show both, "-" none."""
    month = day = seen = False
    for value in values:
        if m := re.fullmatch(NUMERIC_YEAR_LAST, re.sub(TIME_SUFFIX, "", value.strip())):
            first, second, seen = int(m[1]), int(m[2]), True
            month |= first <= 12 < second
            day |= second <= 12 < first
    return "M" if month and not day else "D" if day and not month else "?" if seen else "-"


def month_first_files(values_by_file: dict[str, list[str]]) -> set[str]:
    """The files whose dates are read month first. A spreadsheet saves each file in its own locale, so each
    file follows its own dates; a file whose dates could be either follows the other files (month first
    only if some file is clearly month first and none clearly day first). The default is day first."""
    orders = {name: date_order(values) for name, values in values_by_file.items()}
    default = "M" if "M" in orders.values() and "D" not in orders.values() else "D"
    return {name for name, order in orders.items() if (order if order != "?" else default) == "M"}  # "-": no such dates


def _year(text: str) -> int:
    return int(text) + (2000 if len(text) == 2 else 0)


def clean_account(text: str) -> str:
    """Bank account as digits/letters only (spaces and dashes ignored)."""
    return re.sub(r"[\s-]", "", text.strip()).upper()


def spreadsheet_damaged(text: str) -> bool:
    """True for a long number a spreadsheet turned into scientific notation, e.g. 5.01E+13."""
    return bool(re.fullmatch(r"\d(\.\d+)?E\+\d+", text.strip().upper()))


def normalise_header(text: str) -> str:
    return re.sub(r"[\s-]+", "_", text.strip().lower())


def read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:  # saved by a spreadsheet in a Windows encoding
        return path.read_text(encoding="cp1252", errors="replace")


def csv_reader(text: str):
    """A csv reader for comma-, semicolon- or tab-separated text (spreadsheets save all three)."""
    first = text.split("\n", 1)[0]
    delimiter = max(",;\t", key=first.count) if any(d in first for d in ",;\t") else ","
    return csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)


def find_file(folder: Path, name: str) -> Path | None:
    """folder/name, ignoring the case of the file name (Invoices.csv on a case-sensitive disk)."""
    path = folder / name
    if path.is_file():
        return path
    return next((p for p in folder.iterdir() if p.is_file() and p.name.lower() == name), None)


def parse_csv(path: Path) -> tuple[list[str] | None, list[tuple[int, dict[str, str]]]]:
    """(header as written, [(spreadsheet row, {normalised column: cleaned value})]) skipping blank rows.
    The header is None for an empty file."""
    reader = csv_reader(read_text(path))
    header = next(reader, None)
    if header is None:
        return None, []
    names = [normalise_header(h) for h in header]
    return header, [(row, _clean_record(names, values))
                    for row, values in enumerate(reader, start=2) if any(v.strip() for v in values)]


def read_records(path: Path) -> list[tuple[int, dict[str, str]]]:
    return parse_csv(path)[1]


def _clean_record(names: list[str], values: list[str]) -> dict[str, str]:
    values = values + [""] * (len(names) - len(values))
    record = {n: v.strip() for n, v in zip(names, values)}
    for column in ID_COLUMNS:
        if column in record:
            record[column] = record[column].upper()
    return record


def money(value: Decimal) -> str:
    return str(value.quantize(CENT))


def qty(value: Decimal) -> str:
    return format(value.normalize(), "f")


# ---------------------------------------------------------------- loading

@dataclass
class Vendor:
    vendor_id: str
    vendor_name: str
    bank_account: str
    ifsc: str
    row: int


@dataclass
class PoLine:
    po_number: str
    vendor_id: str
    item_code: str
    qty_ordered: Decimal
    unit_price: Decimal
    gst_rate: Decimal
    row: int


@dataclass
class Receipt:
    grn_number: str
    po_number: str
    item_code: str
    qty_received: Decimal
    row: int


@dataclass
class Paid:
    vendor_id: str
    invoice_number: str
    invoice_date: date
    total_amount: Decimal
    paid_on: str
    row: int


@dataclass
class Pack:
    folder: Path
    vendors: dict[str, Vendor]
    po_lines: dict[tuple[str, str], PoLine]
    po_vendor: dict[str, str]
    receipts: list[Receipt]
    paid: list[Paid]
    invoice_rows: list[tuple[int, dict[str, str]]]
    month_first: set[str] = field(default_factory=set)  # files whose dates a US-locale spreadsheet saved month first


def _read(folder: Path, name: str, problems: list[str]) -> list[tuple[int, dict[str, str]]] | None:
    path = find_file(folder, name)
    if path is None:
        stem = name.removesuffix(".csv")
        other = sorted(p.name for p in folder.iterdir() if p.is_file() and p.stem.lower() == stem
                       and p.suffix.lower() in (".xlsx", ".xls", ".ods", ".numbers", ".txt", ".tsv"))
        hint = f" (found {other[0]}: save it as CSV, e.g. File > Save As > CSV UTF-8)" if other else ""
        problems.append(f"{name} is missing{hint}")
        return None
    header, rows = parse_csv(path)
    if header is None:
        problems.append(f"{name} is empty")
        return None
    missing = [c for c in FILES[name] if c not in {normalise_header(h) for h in header}]
    if missing:
        problems.append(f"{name} is missing column(s) {', '.join(missing)} (found: {', '.join(h.strip() for h in header)})")
        return None
    limit = MAX_INVOICE_ROWS if name == "invoices.csv" else MAX_REFERENCE_ROWS
    if len(rows) > limit:
        problems.append(f"{name} has {len(rows)} rows; the limit is {limit}")
    return rows


def load_pack(folder: str | Path) -> Pack:
    """Read and validate the five files. Raises PackError listing every problem found."""
    folder = Path(folder)
    problems: list[str] = []
    if not folder.is_dir():
        raise PackError([f"folder {folder} does not exist"])
    raw = {name: _read(folder, name, problems) for name in FILES}
    if problems:
        raise PackError(problems)
    month_first = month_first_files({name: [v[c] for _, v in raw[name] for c in columns]
                                     for name, columns in DATE_COLUMNS.items()})

    def need(name: str, row: int, field_name: str, value: str, kind: str = "text"):
        if not value:
            problems.append(f"{name} row {row}: {field_name} is empty")
            return None
        if kind in ("amount", "rate"):
            parsed = parse_rate(value) if kind == "rate" else parse_amount(value)
            if parsed is None:
                problems.append(f"{name} row {row}: {field_name} '{value}' is not a number")
            return parsed
        if kind == "date":
            parsed = parse_date(value, name in month_first)
            if parsed is None:
                problems.append(f"{name} row {row}: {field_name} '{value}' is not a date (use YYYY-MM-DD or DD-MM-YYYY)")
            return parsed
        return value

    vendors: dict[str, Vendor] = {}
    for row, v in raw["vendors.csv"]:
        vid = need("vendors.csv", row, "vendor_id", v["vendor_id"])
        bank = need("vendors.csv", row, "bank_account", v["bank_account"])
        ifsc = need("vendors.csv", row, "ifsc", v["ifsc"])
        if bank and spreadsheet_damaged(bank):
            problems.append(f"vendors.csv row {row}: bank_account '{bank}' was damaged by a spreadsheet "
                            f"(scientific notation); restore the full account number")
        if vid and vid in vendors:
            problems.append(f"vendors.csv row {row}: vendor_id {vid} appears twice")
        elif vid and bank and ifsc:
            vendors[vid] = Vendor(vid, v["vendor_name"], clean_account(bank), ifsc.strip().upper(), row)

    po_lines: dict[tuple[str, str], PoLine] = {}
    po_vendor: dict[str, str] = {}
    for row, v in raw["purchase_orders.csv"]:
        po = need("purchase_orders.csv", row, "po_number", v["po_number"])
        vid = need("purchase_orders.csv", row, "vendor_id", v["vendor_id"])
        item = need("purchase_orders.csv", row, "item_code", v["item_code"])
        q = need("purchase_orders.csv", row, "qty_ordered", v["qty_ordered"], "amount")
        price = need("purchase_orders.csv", row, "unit_price", v["unit_price"], "amount")
        rate = need("purchase_orders.csv", row, "gst_rate", v["gst_rate"], "rate")
        if None in (po, vid, item, q, price, rate):
            continue
        if po in po_vendor and po_vendor[po] != vid:
            problems.append(f"purchase_orders.csv row {row}: {po} has two different vendors")
        if (po, item) in po_lines:
            problems.append(f"purchase_orders.csv row {row}: {po} lists {item} twice")
        po_vendor[po] = vid
        po_lines[(po, item)] = PoLine(po, vid, item, q, price, rate, row)

    receipts = []
    for row, v in raw["goods_receipts.csv"]:
        grn = need("goods_receipts.csv", row, "grn_number", v["grn_number"])
        po = need("goods_receipts.csv", row, "po_number", v["po_number"])
        item = need("goods_receipts.csv", row, "item_code", v["item_code"])
        q = need("goods_receipts.csv", row, "qty_received", v["qty_received"], "amount")
        need("goods_receipts.csv", row, "received_date", v["received_date"], "date")
        if None not in (grn, po, item, q):
            receipts.append(Receipt(grn, po, item, q, row))

    paid = []
    for row, v in raw["paid_history.csv"]:
        vid = need("paid_history.csv", row, "vendor_id", v["vendor_id"])
        num = need("paid_history.csv", row, "invoice_number", v["invoice_number"])
        d = need("paid_history.csv", row, "invoice_date", v["invoice_date"], "date")
        total = need("paid_history.csv", row, "total_amount", v["total_amount"], "amount")
        paid_on = need("paid_history.csv", row, "paid_on", v["paid_on"], "date")
        if None not in (vid, num, d, total, paid_on):
            paid.append(Paid(vid, num, d, total, paid_on.isoformat(), row))

    if not raw["invoices.csv"]:
        problems.append("invoices.csv has no invoice rows")
    if problems:
        raise PackError(problems)
    return Pack(folder, vendors, po_lines, po_vendor, receipts, paid, raw["invoices.csv"], month_first)


# ---------------------------------------------------------------- checking

@dataclass
class Line:
    row: int
    raw: dict[str, str]
    vendor_id: str
    invoice_number: str
    values: dict[str, Decimal] = field(default_factory=dict)
    invoice_date: date | None = None
    reasons: dict[str, list[str]] = field(default_factory=dict)
    po_line: PoLine | None = None

    def flag(self, code: str, detail: str) -> None:
        self.reasons.setdefault(code, []).append(detail)


@dataclass
class Invoice:
    key: tuple[str, str]
    vendor_id: str
    invoice_number: str
    lines: list[Line]
    reasons: dict[str, list[str]] = field(default_factory=dict)
    references: list[str] = field(default_factory=list)

    def flag(self, code: str, detail: str) -> None:
        self.reasons.setdefault(code, []).append(detail)

    @property
    def total(self) -> Decimal:
        return sum((ln.values.get("total_amount", Decimal(0)) for ln in self.lines), Decimal(0))

    @property
    def total_known(self) -> bool:
        """Every line's total_amount could be read (R7 compares totals only then)."""
        return all("total_amount" in ln.values for ln in self.lines)

    @property
    def invoice_date(self) -> date | None:
        dates = {ln.invoice_date for ln in self.lines}
        return dates.pop() if len(dates) == 1 else None

    @property
    def all_reasons(self) -> dict[str, list[str]]:
        merged: dict[str, list[str]] = {}
        for ln in self.lines:
            for code, details in ln.reasons.items():
                merged.setdefault(code, []).extend(details)
        for code, details in self.reasons.items():
            merged.setdefault(code, []).extend(details)
        return dict(sorted(merged.items()))


NUMERIC = ["qty_billed", "unit_price", "taxable_value", "gst_rate", "gst_amount", "total_amount"]


def _parse_line(row: int, raw: dict[str, str], month_first: bool = False) -> Line:
    line = Line(row, raw, raw["vendor_id"], raw["invoice_number"])
    for name in FILES["invoices.csv"]:
        if not raw[name]:
            line.flag("R1", f"invoices.csv row {row}: {name} is empty")
    for name in NUMERIC:
        if raw[name]:
            value = parse_rate(raw[name]) if name == "gst_rate" else parse_amount(raw[name])
            if value is None:
                why = ("is negative (credit notes are not handled here)" if raw[name].strip().startswith("-")
                       else "is not a number")
                line.flag("R1", f"invoices.csv row {row}: {name} '{raw[name]}' {why}")
            else:
                line.values[name] = value
    if raw["invoice_date"]:
        line.invoice_date = parse_date(raw["invoice_date"], month_first)
        if line.invoice_date is None:
            line.flag("R1", f"invoices.csv row {row}: invoice_date '{raw['invoice_date']}' is not a date (use YYYY-MM-DD or DD-MM-YYYY)")
    for name in ("qty_billed", "unit_price"):
        if line.values.get(name) == 0:
            line.flag("R1", f"invoices.csv row {row}: {name} is zero")
    return line


def check_pack(pack: Pack) -> dict:
    """Apply rules R1-R8 and return the run result (plain JSON-ready dict)."""
    # Group rows into invoices by vendor and normalised number, in order of first appearance.
    invoices: dict[tuple[str, str], Invoice] = {}
    for row, raw in pack.invoice_rows:
        line = _parse_line(row, raw, "invoices.csv" in pack.month_first)
        norm = normalise_invoice_number(line.invoice_number)
        key = (line.vendor_id, norm) if line.vendor_id and norm else ("?", f"row-{row}")
        if key not in invoices:
            invoices[key] = Invoice(key, line.vendor_id, line.invoice_number, [])
        invoices[key].lines.append(line)

    # Line checks that need no other invoice: R2, R4, R5, R8.
    for inv in invoices.values():
        for ln in inv.lines:
            vendor = pack.vendors.get(ln.vendor_id)
            if ln.vendor_id and vendor is None:
                ln.flag("R2", f"invoices.csv row {ln.row}: vendor {ln.vendor_id} is not in vendors.csv")
            po = ln.raw["po_number"]
            item = ln.raw["item_code"]
            if po and po not in pack.po_vendor:
                ln.flag("R2", f"invoices.csv row {ln.row}: {po} is not in purchase_orders.csv")
            elif po and ln.vendor_id and pack.po_vendor[po] != ln.vendor_id:
                ln.flag("R2", f"invoices.csv row {ln.row}: {po} belongs to vendor {pack.po_vendor[po]}, not {ln.vendor_id}")
            elif po and item and (po, item) not in pack.po_lines:
                ln.flag("R2", f"invoices.csv row {ln.row}: {po} has no line for item {item}")
            elif po and item:
                ln.po_line = pack.po_lines[(po, item)]
                inv.references.append(f"purchase_orders.csv row {ln.po_line.row}")

            v = ln.values
            if ln.po_line and "unit_price" in v:
                limit = ln.po_line.unit_price * PRICE_TOLERANCE
                if v["unit_price"] > limit:
                    ln.flag("R4", f"invoices.csv row {ln.row}: unit price {v['unit_price']} is above the PO price "
                                  f"{ln.po_line.unit_price} + 2% = {qty(limit)} (purchase_orders.csv row {ln.po_line.row})")
            if {"qty_billed", "unit_price", "taxable_value"} <= v.keys():
                expected = v["qty_billed"] * v["unit_price"]
                if abs(v["taxable_value"] - expected) > TOLERANCE:
                    ln.flag("R5", f"invoices.csv row {ln.row}: taxable value {v['taxable_value']} should be "
                                  f"{qty(v['qty_billed'])} x {v['unit_price']} = {money(expected)}")
            if {"taxable_value", "gst_rate", "gst_amount"} <= v.keys():
                expected = v["taxable_value"] * v["gst_rate"] / 100
                if abs(v["gst_amount"] - expected) > TOLERANCE:
                    ln.flag("R5", f"invoices.csv row {ln.row}: GST {v['gst_amount']} should be "
                                  f"{v['taxable_value']} x {qty(v['gst_rate'])}% = {money(expected)}")
            if {"taxable_value", "gst_amount", "total_amount"} <= v.keys():
                expected = v["taxable_value"] + v["gst_amount"]
                if abs(v["total_amount"] - expected) > TOLERANCE:
                    ln.flag("R5", f"invoices.csv row {ln.row}: total {v['total_amount']} should be "
                                  f"{v['taxable_value']} + {v['gst_amount']} = {money(expected)}")
            if ln.po_line and "gst_rate" in v and v["gst_rate"] != ln.po_line.gst_rate:
                ln.flag("R5", f"invoices.csv row {ln.row}: GST rate {qty(v['gst_rate'])}% differs from the PO rate "
                              f"{qty(ln.po_line.gst_rate)}% (purchase_orders.csv row {ln.po_line.row})")
            if ln.raw["bank_account"] and spreadsheet_damaged(ln.raw["bank_account"]):
                ln.flag("R1", f"invoices.csv row {ln.row}: bank_account '{ln.raw['bank_account']}' was damaged by a "
                              f"spreadsheet (scientific notation); restore the full account number")
            elif vendor and (ln.raw["bank_account"] or ln.raw["ifsc"]):
                # Either field that is present and different is a bank change (a blank one is also R1).
                account_differs = bool(ln.raw["bank_account"]) and clean_account(ln.raw["bank_account"]) != vendor.bank_account
                ifsc_differs = bool(ln.raw["ifsc"]) and ln.raw["ifsc"].strip().upper() != vendor.ifsc
                if account_differs or ifsc_differs:
                    ln.flag("R8", f"invoices.csv row {ln.row}: pay-to account {ln.raw['bank_account']} / {ln.raw['ifsc']} "
                                  f"differs from the verified {vendor.bank_account} / {vendor.ifsc} (vendors.csv row {vendor.row})")

    # Invoice-level duplicate checks: R6, R7 (in order of first appearance).
    seen: list[Invoice] = []
    paid_by_key = {(p.vendor_id, normalise_invoice_number(p.invoice_number)): p for p in pack.paid}
    for inv in invoices.values():
        if inv.key[0] != "?":
            spellings = sorted({ln.invoice_number for ln in inv.lines})
            if len(spellings) > 1:
                inv.flag("R6", f"the same invoice number is written {len(spellings)} ways: {', '.join(spellings)} "
                               f"(invoices.csv rows {', '.join(str(ln.row) for ln in inv.lines)})")
            p = paid_by_key.get(inv.key)
            if p:
                inv.flag("R6", f"{p.invoice_number} was already paid on {p.paid_on} "
                               f"(paid_history.csv row {p.row})")
                inv.references.append(f"paid_history.csv row {p.row}")
            lines_by_item: dict[tuple[str, str], list[int]] = {}
            for ln in inv.lines:
                lines_by_item.setdefault((ln.raw["po_number"], ln.raw["item_code"]), []).append(ln.row)
            for (po, item), rows in lines_by_item.items():
                if len(rows) > 1:
                    inv.flag("R6", f"{item} on {po} is billed {len(rows)} times in this invoice "
                                   f"(invoices.csv rows {', '.join(map(str, rows))})")
        if "R6" not in inv.reasons and inv.key[0] != "?" and inv.invoice_date and inv.total_known:
            for p in pack.paid:
                if (p.vendor_id == inv.vendor_id and p.invoice_date == inv.invoice_date
                        and abs(p.total_amount - inv.total) <= TOLERANCE):
                    inv.flag("R7", f"same vendor, date ({p.invoice_date}) and total ({money(p.total_amount)}) as paid invoice "
                                   f"{p.invoice_number} (paid_history.csv row {p.row})")
                    inv.references.append(f"paid_history.csv row {p.row}")
            for other in seen:
                if (other.vendor_id == inv.vendor_id and other.total_known and other.invoice_date == inv.invoice_date
                        and abs(other.total - inv.total) <= TOLERANCE):
                    inv.flag("R7", f"same vendor, date ({other.invoice_date}) and total ({money(other.total)}) as invoice "
                                   f"{other.invoice_number} earlier in this pack (invoices.csv row {other.lines[0].row})")
        seen.append(inv)

    # R3: walk rows in file order; each passing row uses up received quantity of its PO line.
    received: dict[tuple[str, str], Decimal] = {}
    grn_rows: dict[tuple[str, str], list[int]] = {}
    for rc in pack.receipts:
        received[(rc.po_number, rc.item_code)] = received.get((rc.po_number, rc.item_code), Decimal(0)) + rc.qty_received
        grn_rows.setdefault((rc.po_number, rc.item_code), []).append(rc.row)
    used: dict[tuple[str, str], Decimal] = {}
    line_owner = {id(ln): inv for inv in invoices.values() for ln in inv.lines}
    all_lines = sorted((ln for inv in invoices.values() for ln in inv.lines), key=lambda ln: ln.row)
    for ln in all_lines:
        inv = line_owner[id(ln)]
        if inv.reasons.get("R6") or inv.reasons.get("R7") or "R1" in ln.reasons or "R2" in ln.reasons or not ln.po_line:
            continue
        k = (ln.po_line.po_number, ln.po_line.item_code)
        available = received.get(k, Decimal(0)) - used.get(k, Decimal(0))
        billed = ln.values["qty_billed"]
        source = f"goods_receipts.csv row(s) {', '.join(map(str, grn_rows.get(k, [])))}" if k in grn_rows else "no receipt in goods_receipts.csv"
        if billed > available:
            ln.flag("R3", f"invoices.csv row {ln.row}: billed {qty(billed)} of {k[1]} on {k[0]}, but only {qty(available)} "
                          f"received and not yet billed ({source})")
        else:
            used[k] = used.get(k, Decimal(0)) + billed
        if k in grn_rows:
            inv.references.extend(f"goods_receipts.csv row {r}" for r in grn_rows[k])

    # Results.
    results = []
    payable = held = Decimal(0)
    bank_changed: set[str] = set()
    for inv in invoices.values():
        reasons = inv.all_reasons
        decision = "HOLD" if reasons else "PAY"
        if decision == "PAY":
            payable += inv.total
        else:
            held += inv.total
        if "R8" in reasons:
            bank_changed.add(inv.vendor_id)
        vendor = pack.vendors.get(inv.vendor_id)
        results.append({
            "vendor_id": inv.vendor_id,
            "vendor_name": vendor.vendor_name if vendor else "",
            "invoice_number": inv.invoice_number,
            "invoice_date": inv.invoice_date.isoformat() if inv.invoice_date else "",
            "total": money(inv.total),
            "decision": decision,
            "reasons": list(reasons),
            "details": [f"{code} {REASONS[code]}: {d}" for code, ds in reasons.items() for d in ds],
            "sources": [f"invoices.csv row {ln.row}" for ln in inv.lines] + sorted(set(inv.references), key=_source_order),
        })
    return {
        "pack_status": "OK",
        "pack": str(pack.folder),
        "invoices": results,
        "payable_total": money(payable),
        "held_total": money(held),
        "bank_change_vendors": sorted(bank_changed),
        "counts": {"invoices": len(results), "pay": sum(r["decision"] == "PAY" for r in results),
                   "hold": sum(r["decision"] == "HOLD" for r in results)},
        **({"date_note": MONTH_FIRST_NOTE.format(files=", ".join(sorted(pack.month_first)))} if pack.month_first else {}),
    }


MONTH_FIRST_NOTE = ("Dates in {files} are written month first, as a US-locale spreadsheet saves them "
                    "(11/20/2026 = 20 Nov 2026), so they were read month first.")


def _source_order(source: str) -> tuple[str, int]:
    name, _, row = source.rpartition(" row ")
    return (name, int(row) if row.isdigit() else 0)


def run(folder: str | Path) -> dict:
    """Load and check a pack. A pack that cannot be checked returns pack_status PACK_ERROR."""
    try:
        pack = load_pack(folder)
    except PackError as err:
        return {"pack_status": "PACK_ERROR", "pack": str(folder), "problems": err.problems, "invoices": [],
                "payable_total": "0.00", "held_total": "0.00", "bank_change_vendors": [],
                "counts": {"invoices": 0, "pay": 0, "hold": 0}}
    return check_pack(pack)
