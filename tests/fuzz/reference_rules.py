"""A second, independent implementation of the rules in RUBRIC.md, for differential testing.

It was written from RUBRIC.md and the hand-worked cases only, without looking at src/prg/rules.py, and
then compared with it on random packs (tests/fuzz/fuzz.py). Lines marked "RUBRIC section 1" follow
choices that the first version of the rubric did not state; the fuzzing found them and the rubric now
states them. Standard library only. Entry point: reference_run(folder) -> dict.
"""

from __future__ import annotations

import csv
import io
import os
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

# ---------------------------------------------------------------------------
# Input spec (RUBRIC section 1)
# ---------------------------------------------------------------------------

FILES = {
    "vendors.csv": (["vendor_id", "vendor_name", "bank_account", "ifsc"], 500),
    "purchase_orders.csv": (
        ["po_number", "vendor_id", "item_code", "qty_ordered", "unit_price", "gst_rate"],
        500,
    ),
    "goods_receipts.csv": (
        ["grn_number", "po_number", "item_code", "qty_received", "received_date"],
        500,
    ),
    "paid_history.csv": (
        ["vendor_id", "invoice_number", "invoice_date", "total_amount", "paid_on"],
        500,
    ),
    "invoices.csv": (
        [
            "invoice_number", "vendor_id", "invoice_date", "po_number", "item_code",
            "qty_billed", "unit_price", "taxable_value", "gst_rate", "gst_amount",
            "total_amount", "bank_account", "ifsc",
        ],
        200,
    ),
}

# Which columns of the reference files must be numbers / dates / bank accounts.
REF_NUMBERS = {
    "vendors.csv": [],
    "purchase_orders.csv": ["qty_ordered", "unit_price", "gst_rate"],
    "goods_receipts.csv": ["qty_received"],
    "paid_history.csv": ["total_amount"],
}
REF_DATES = {
    "vendors.csv": [],
    "purchase_orders.csv": [],
    "goods_receipts.csv": ["received_date"],
    "paid_history.csv": ["invoice_date", "paid_on"],
}

INV_NUMBERS = ["qty_billed", "unit_price", "taxable_value", "gst_rate", "gst_amount", "total_amount"]

ONE = Decimal("1.00")
TWO_PLACES = Decimal("0.01")


class PackError(Exception):
    pass


def norm_header(h: str) -> str:
    # "case, extra spaces, and a space or hyphen in place of `_` are ignored"
    h = h.strip().lower()
    h = re.sub(r"[\s\-_]+", "_", h)
    return h


def read_text(path: str) -> str:
    raw = open(path, "rb").read()
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("cp1252")  # "Windows encoding"


def load_csv(folder: str, name: str) -> list[dict]:
    required, limit = FILES[name]
    path = os.path.join(folder, name)
    if not os.path.isfile(path):
        raise PackError(f"missing file {name}")
    reader = csv.reader(io.StringIO(read_text(path), newline=""))
    rows = list(reader)
    if not rows:
        raise PackError(f"{name} is empty (no header)")
    header = [norm_header(h) for h in rows[0]]
    col = {}
    for i, h in enumerate(header):
        col.setdefault(h, i)
    for r in required:
        if r not in col:
            raise PackError(f"{name}: missing column {r}")
    out = []
    for n, row in enumerate(rows[1:], start=2):
        if all(c.strip() == "" for c in row):
            continue  # fully blank line
        rec = {"_row": n}
        for r in required:
            i = col[r]
            rec[r] = row[i].strip() if i < len(row) else ""
            # RUBRIC section 1: ids and IFSC ignore case, accounts ignore spaces and dashes
            if r in ("vendor_id", "po_number", "item_code", "ifsc"):
                rec[r] = rec[r].upper()
            if r == "bank_account":
                rec[r] = re.sub(r"[\s-]", "", rec[r])
        out.append(rec)
    if len(out) > limit:
        raise PackError(f"{name}: {len(out)} rows, over the limit of {limit}")
    return out


# ---------------------------------------------------------------------------
# Value parsing
# ---------------------------------------------------------------------------

_NUM_RE = re.compile(r"^-?\d+(\.\d+)?$|^-?\.\d+$")


def parse_number(s: str) -> Decimal | None:
    """Amount/quantity: commas and a rupee sign allowed. None if unreadable."""
    t = s.replace("₹", "").replace(",", "").strip()
    if t.startswith("-"):  # RUBRIC section 1: a negative number is unreadable
        return None
    if not _NUM_RE.match(t):
        return None
    try:
        return Decimal(t)
    except InvalidOperation:
        return None


_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}


def parse_date(s: str) -> date | None:
    t = s.strip()
    m = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", t)
    try:
        if m:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        m = re.fullmatch(r"(\d{1,2})[-/](\d{1,2})[-/](\d{4})", t)  # day first
        if m:
            return date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
        m = re.fullmatch(r"(\d{1,2})-([A-Za-z]{3})-(\d{4})", t)  # 1-Dec-2026
        if m and m.group(2).lower() in _MONTHS:
            return date(int(m.group(3)), _MONTHS[m.group(2).lower()], int(m.group(1)))
    except ValueError:
        return None
    return None


def bank_ok(s: str) -> bool:
    # A bank account is digits only; "5.01E+13" (Excel damage) is unreadable.
    return bool(re.fullmatch(r"\d+", s.strip()))


def same_number_key(num: str) -> tuple:
    """RUBRIC 'Same number (R6)'."""
    s = num.lower()
    parts = re.split(r"[-/ .]+", s)
    tokens = []
    for p in parts:
        for tok in re.findall(r"[a-z]+|\d+|[^a-z\d]+", p):
            if tok.isdigit():
                tok = tok.lstrip("0") or "0"
            tokens.append(tok)
    return tuple(tokens)


def money(d: Decimal) -> str:
    return str(d.quantize(TWO_PLACES))


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def _pack_error() -> dict:
    return {
        "pack_status": "PACK_ERROR",
        "invoices": [],
        "payable_total": "0.00",
        "held_total": "0.00",
        "bank_change_vendors": [],
    }


def _check_reference(name: str, rows: list[dict]) -> None:
    required, _ = FILES[name]
    for r in rows:
        for c in required:
            if r[c] == "":
                raise PackError(f"{name} row {r['_row']}: empty {c}")
        for c in REF_NUMBERS[name]:
            if parse_number(r[c]) is None:
                raise PackError(f"{name} row {r['_row']}: unreadable {c}")
        for c in REF_DATES[name]:
            if parse_date(r[c]) is None:
                raise PackError(f"{name} row {r['_row']}: unreadable {c}")
        if name == "vendors.csv" and not bank_ok(r["bank_account"]):
            raise PackError(f"{name} row {r['_row']}: damaged bank_account")
    if name == "vendors.csv":  # RUBRIC section 1: each vendor_id once
        ids = [r["vendor_id"] for r in rows]
        if len(ids) != len(set(ids)):
            raise PackError("vendors.csv: a vendor_id appears twice")


def reference_run(folder: str) -> dict:
    try:
        data = {name: load_csv(folder, name) for name in FILES}
        for name in ("vendors.csv", "purchase_orders.csv", "goods_receipts.csv", "paid_history.csv"):
            _check_reference(name, data[name])
    except PackError:
        return _pack_error()

    vendors = {v["vendor_id"]: v for v in data["vendors.csv"]}
    po_lines = {}
    po_vendor = {}
    for p in data["purchase_orders.csv"]:
        po_lines[(p["po_number"], p["item_code"])] = p
        po_vendor.setdefault(p["po_number"], set()).add(p["vendor_id"])
    received: dict[tuple, Decimal] = {}
    for g in data["goods_receipts.csv"]:
        k = (g["po_number"], g["item_code"])
        received[k] = received.get(k, Decimal(0)) + parse_number(g["qty_received"])
    paid = [
        {
            "vendor_id": p["vendor_id"],
            "key": same_number_key(p["invoice_number"]),
            "date": parse_date(p["invoice_date"]),
            "total": parse_number(p["total_amount"]),
        }
        for p in data["paid_history.csv"]
    ]

    # ---- parse lines, line-level rules R1 R2 R4 R5 R8 ----
    lines = []
    for r in data["invoices.csv"]:
        L = {"row": r, "reasons": set()}
        num = {c: parse_number(r[c]) for c in INV_NUMBERS}
        L["num"] = num
        L["date"] = parse_date(r["invoice_date"])
        # R1
        r1 = False
        for c in FILES["invoices.csv"][0]:
            if r[c] == "":
                r1 = True
        for c in INV_NUMBERS:
            if r[c] != "" and num[c] is None:
                r1 = True
        if r["invoice_date"] != "" and L["date"] is None:
            r1 = True
        if r["bank_account"] != "" and not bank_ok(r["bank_account"]):
            r1 = True
        if num["qty_billed"] is not None and num["qty_billed"] == 0:
            r1 = True
        if num["unit_price"] is not None and num["unit_price"] == 0:
            r1 = True
        if r1:
            L["reasons"].add("R1")
        # R2
        vid, po, item = r["vendor_id"], r["po_number"], r["item_code"]
        r2 = False
        if vid != "" and vid not in vendors:
            r2 = True
        if po != "":
            if po not in po_vendor:
                r2 = True
            elif vid != "" and vid not in po_vendor[po]:
                r2 = True
            elif item != "" and (po, item) not in po_lines:
                r2 = True
        if r2:
            L["reasons"].add("R2")
        pol = None
        if not r2 and po != "" and item != "":
            pol = po_lines.get((po, item))
            if pol is not None and vid != "" and pol["vendor_id"] != vid:
                pol = None  # should not happen: covered by R2 above
        L["po_line"] = pol
        # R4
        if pol is not None and num["unit_price"] is not None:
            if num["unit_price"] > parse_number(pol["unit_price"]) * Decimal("1.02"):
                L["reasons"].add("R4")
        # R5
        q, up, tv, gr, ga, tot = (num[c] for c in INV_NUMBERS)
        r5 = False
        if q is not None and up is not None and tv is not None and abs(tv - q * up) > ONE:
            r5 = True
        if tv is not None and gr is not None and ga is not None and abs(ga - tv * gr / 100) > ONE:
            r5 = True
        if tot is not None and tv is not None and ga is not None and abs(tot - (tv + ga)) > ONE:
            r5 = True
        if pol is not None and gr is not None and gr != parse_number(pol["gst_rate"]):
            r5 = True
        if r5:
            L["reasons"].add("R5")
        # R8
        v = vendors.get(vid)
        if v is not None:
            if bank_ok(r["bank_account"]) and r["bank_account"] != v["bank_account"]:
                L["reasons"].add("R8")
            if r["ifsc"] != "" and r["ifsc"] != v["ifsc"]:
                L["reasons"].add("R8")
        lines.append(L)

    # ---- group into invoices: same vendor + same number ----
    invoices = []
    by_key = {}
    for L in lines:
        k = (L["row"]["vendor_id"], same_number_key(L["row"]["invoice_number"]))
        if k not in by_key:
            inv = {"key": k, "lines": [], "reasons": set()}
            by_key[k] = inv
            invoices.append(inv)
        by_key[k]["lines"].append(L)

    for inv in invoices:
        ls = inv["lines"]
        first = ls[0]["row"]
        inv["vendor_id"] = first["vendor_id"]
        inv["invoice_number"] = first["invoice_number"]
        tots = [L["num"]["total_amount"] for L in ls]
        inv["total"] = sum(tots, Decimal(0)) if all(t is not None for t in tots) else None
        dates = {L["date"] for L in ls}
        inv["date"] = ls[0]["date"] if len(dates) == 1 else None

    # ---- R6 ----
    for inv in invoices:
        vid, key = inv["key"]
        if any(p["vendor_id"] == vid and p["key"] == key for p in paid):
            inv["reasons"].add("R6")
        if len({L["row"]["invoice_number"] for L in inv["lines"]}) > 1:
            inv["reasons"].add("R6")
        seen = set()
        for L in inv["lines"]:
            pk = (L["row"]["po_number"], L["row"]["item_code"])
            if pk[0] == "" or pk[1] == "":
                continue
            if pk in seen:
                inv["reasons"].add("R6")
            seen.add(pk)

    # ---- R7 ----
    def match(d1, t1, d2, t2):
        return d1 is not None and d2 is not None and t1 is not None and t2 is not None \
            and d1 == d2 and abs(t1 - t2) <= ONE

    for i, inv in enumerate(invoices):
        if "R6" in inv["reasons"]:
            continue
        vid, key = inv["key"]
        hit = any(
            p["vendor_id"] == vid and p["key"] != key and match(inv["date"], inv["total"], p["date"], p["total"])
            for p in paid
        )
        if not hit:
            hit = any(
                o["key"][0] == vid and o["key"][1] != key and match(inv["date"], inv["total"], o["date"], o["total"])
                for o in invoices[:i]
            )
        if hit:
            inv["reasons"].add("R7")

    # ---- R3: running total, top to bottom ----
    inv_of_line = {}
    for inv in invoices:
        for L in inv["lines"]:
            inv_of_line[id(L)] = inv
    billed: dict[tuple, Decimal] = {}
    for L in lines:
        inv = inv_of_line[id(L)]
        if "R1" in L["reasons"] or "R2" in L["reasons"]:
            continue
        if "R6" in inv["reasons"] or "R7" in inv["reasons"]:
            continue
        if L["po_line"] is None:
            continue
        k = (L["row"]["po_number"], L["row"]["item_code"])
        q = L["num"]["qty_billed"]
        so_far = billed.get(k, Decimal(0))
        if so_far + q > received.get(k, Decimal(0)):
            L["reasons"].add("R3")
        else:
            billed[k] = so_far + q

    # ---- decisions and totals ----
    payable = Decimal(0)
    held = Decimal(0)
    bank_change = set()
    out = []
    for inv in invoices:
        reasons = set(inv["reasons"])
        for L in inv["lines"]:
            reasons |= L["reasons"]
        decision = "HOLD" if reasons else "PAY"
        line_sum = sum((L["num"]["total_amount"] or Decimal(0) for L in inv["lines"]), Decimal(0))
        if decision == "PAY":
            payable += line_sum
        else:
            held += line_sum
        if "R8" in reasons:
            bank_change.add(inv["vendor_id"])
        out.append({
            "vendor_id": inv["vendor_id"],
            "invoice_number": inv["invoice_number"],
            "decision": decision,
            "reasons": sorted(reasons, key=lambda x: int(x[1:])),
        })
    return {
        "pack_status": "OK",
        "invoices": out,
        "payable_total": money(payable),
        "held_total": money(held),
        "bank_change_vendors": sorted(bank_change),
    }


if __name__ == "__main__":
    import json
    import sys

    print(json.dumps(reference_run(sys.argv[1]), indent=2))
