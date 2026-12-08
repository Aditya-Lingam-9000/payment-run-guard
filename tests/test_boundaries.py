"""Edge values, straight from the words of RUBRIC.md section 3. Each pack is one vendor (V1), one PO line
(P1 / ITEM, 100 ordered at 100.00, GST 18%) and receipts of 100 units, unless the test says otherwise."""
from decimal import Decimal
from pathlib import Path

import pytest

from prg.rules import run

VENDOR = ["V1", "Test Vendor", "31234567890", "MOCK0TEST01"]
HEADERS = {
    "vendors.csv": "vendor_id,vendor_name,bank_account,ifsc",
    "purchase_orders.csv": "po_number,vendor_id,item_code,qty_ordered,unit_price,gst_rate",
    "goods_receipts.csv": "grn_number,po_number,item_code,qty_received,received_date",
    "paid_history.csv": "vendor_id,invoice_number,invoice_date,total_amount,paid_on",
    "invoices.csv": "invoice_number,vendor_id,invoice_date,po_number,item_code,qty_billed,unit_price,taxable_value,"
                    "gst_rate,gst_amount,total_amount,bank_account,ifsc",
}


def line(number, qty=10, price="100.00", *, taxable=None, gst=None, total=None, rate=18, vendor=VENDOR,
         date="2026-12-01", item="ITEM", po="P1"):
    """An invoice line whose amounts are right unless overridden."""
    q, p = Decimal(str(qty)), Decimal(price)
    t = Decimal(taxable) if taxable is not None else (q * p).quantize(Decimal("0.01"))
    g = Decimal(gst) if gst is not None else (t * rate / 100).quantize(Decimal("0.01"))
    tot = Decimal(total) if total is not None else t + g
    return [number, vendor[0], date, po, item, str(qty), price, str(t), str(rate), str(g), str(tot), vendor[2], vendor[3]]


def pack(tmp_path: Path, invoices, received=(100,), paid=(), vendors=(VENDOR,), po_lines=None) -> dict:
    files = {
        "vendors.csv": [list(v) for v in vendors],
        "purchase_orders.csv": po_lines or [["P1", "V1", "ITEM", "100", "100.00", "18"]],
        "goods_receipts.csv": [[f"G{n}", *(map(str, r) if isinstance(r, tuple) else ("P1", "ITEM", str(r))),
                                "2026-11-30"]
                               for n, r in enumerate(received)],
        "paid_history.csv": [list(p) for p in paid],
        "invoices.csv": invoices,
    }
    for name, data in files.items():
        (tmp_path / name).write_text("\n".join([HEADERS[name]] + [",".join(r) for r in data]) + "\n")
    result = run(tmp_path)
    assert result["pack_status"] == "OK", result.get("problems")
    return {i["invoice_number"]: i["reasons"] for i in result["invoices"]}


# R4: "unit_price > PO unit_price x 1.02 (exactly 2% above is allowed)"
@pytest.mark.parametrize("price,reasons", [("100.00", []), ("102.00", []), ("102.01", ["R4"]), ("99.00", [])])
def test_price_tolerance(tmp_path, price, reasons):
    assert pack(tmp_path, [line("A", price=price)]) == {"A": reasons}


# R5: each difference "beyond ₹1" fails; exactly ₹1.00 is within
@pytest.mark.parametrize("field,value,reasons", [
    ("taxable", "1001.00", []), ("taxable", "999.00", []), ("taxable", "1001.01", ["R5"]),
    ("gst", "181.00", []), ("gst", "178.99", ["R5"]),
    ("total", "1181.00", []), ("total", "1178.99", ["R5"]),
])
def test_math_within_one_rupee(tmp_path, field, value, reasons):
    kwargs = {field: value}
    if field == "taxable":  # keep GST and total consistent with the stated taxable value
        kwargs["gst"] = str((Decimal(value) * 18 / 100).quantize(Decimal("0.01")))
        kwargs["total"] = str(Decimal(value) + Decimal(kwargs["gst"]))
    assert pack(tmp_path, [line("A", **kwargs)]) == {"A": reasons}


def test_gst_rate_differs_from_po(tmp_path):
    assert pack(tmp_path, [line("A", rate=12)]) == {"A": ["R5"]}


def test_zero_gst_rate_on_a_zero_rated_po(tmp_path):
    assert pack(tmp_path, [line("A", rate=0)], po_lines=[["P1", "V1", "ITEM", "100", "100.00", "0"]]) == {"A": []}


# R3: running total down the file; a line that breaks R3 is not added
def test_billing_exactly_what_was_received(tmp_path):
    assert pack(tmp_path, [line("A", qty=100)]) == {"A": []}
    assert pack(tmp_path, [line("A", qty=101)]) == {"A": ["R3"]}


def test_receipts_add_up(tmp_path):
    assert pack(tmp_path, [line("A", qty=100)], received=(60, 40)) == {"A": []}


def test_second_invoice_goes_over(tmp_path):
    assert pack(tmp_path, [line("A", qty=60), line("B", qty=50)]) == {"A": [], "B": ["R3"]}


def test_line_that_breaks_r3_is_not_counted(tmp_path):
    assert pack(tmp_path, [line("A", qty=60), line("B", qty=50), line("C", qty=40)]) == {"A": [], "B": ["R3"], "C": []}


def test_duplicate_invoice_does_not_use_up_the_receipt(tmp_path):
    paid = [["V1", "A", "2026-11-20", "100.00", "2026-11-25"]]
    invoices = [line("a", qty=100), line("B", qty=100, date="2026-12-02")]
    assert pack(tmp_path, invoices, paid=paid) == {"a": ["R6"], "B": []}


def test_decimal_quantities(tmp_path):
    assert pack(tmp_path, [line("A", qty="99.5")]) == {"A": []}
    assert pack(tmp_path, [line("A", qty="100.001")]) == {"A": ["R3"]}


# R6 / R7
def test_same_number_for_two_vendors_is_not_a_duplicate(tmp_path):
    other = ["V2", "Other Vendor", "41234567890", "MOCK0TEST02"]
    po = [["P1", "V1", "ITEM", "100", "100.00", "18"], ["P2", "V2", "ITEM", "100", "100.00", "18"]]
    invoices = [line("INV-1", qty=10), line("inv 1", qty=10, vendor=other, po="P2")]
    got = pack(tmp_path, invoices, vendors=(VENDOR, other), po_lines=po, received=(100, ("P2", "ITEM", 100)))
    assert got == {"INV-1": [], "inv 1": []}


@pytest.mark.parametrize("paid_total,reasons", [("1180.00", ["R7"]), ("1181.00", ["R7"]), ("1181.01", [])])
def test_resent_invoice_within_one_rupee(tmp_path, paid_total, reasons):
    paid = [["V1", "OLD-1", "2026-12-01", paid_total, "2026-12-02"]]
    assert pack(tmp_path, [line("NEW-1")], paid=paid) == {"NEW-1": reasons}


def test_resent_invoice_on_another_date_is_fine(tmp_path):
    paid = [["V1", "OLD-1", "2026-11-30", "1180.00", "2026-12-02"]]
    assert pack(tmp_path, [line("NEW-1")], paid=paid) == {"NEW-1": []}


# R1
@pytest.mark.parametrize("qty,price", [("0", "100.00"), ("10", "0")])
def test_zero_quantity_or_price(tmp_path, qty, price):
    row = line("A", qty=10)
    row[5], row[6] = qty, price
    assert "R1" in pack(tmp_path, [row])["A"]


# R8
def test_ifsc_change_alone_is_a_bank_change(tmp_path):
    row = line("A")
    row[12] = "MOCK0EVIL99"
    assert pack(tmp_path, [row]) == {"A": ["R8"]}


def test_account_written_with_spaces_is_the_same_account(tmp_path):
    row = line("A")
    row[11], row[12] = "3123 4567 890", "mock0test01"
    assert pack(tmp_path, [row]) == {"A": []}


def test_changed_ifsc_with_a_blank_account_is_still_a_bank_change(tmp_path):
    """Found by differential fuzzing: the fraud warning must not depend on every bank field being filled."""
    row = line("A")
    row[11], row[12] = "", "MOCK0EVIL99"
    assert pack(tmp_path, [row]) == {"A": ["R1", "R8"]}


def test_resent_check_still_runs_when_another_field_is_broken(tmp_path):
    """Found by differential fuzzing: a zero quantity (R1) must not hide that the invoice repeats an earlier one."""
    second = line("B")
    second[5] = "0"
    assert pack(tmp_path, [line("A"), second]) == {"A": [], "B": ["R1", "R5", "R7"]}


def test_unreadable_total_is_not_compared_for_resends(tmp_path):
    first = line("A")
    first[10] = "lots"
    assert pack(tmp_path, [first, line("B")]) == {"A": ["R1"], "B": []}


# ---- sentences added to RUBRIC.md after a cold read by someone who had never seen it

# R4: "compared exactly with no rounding ... PO 9.80 gives a limit of 9.996, so 10.00 is held"
def test_price_limit_is_not_rounded(tmp_path):
    po = [["P1", "V1", "ITEM", "100", "9.80", "18"]]
    assert pack(tmp_path, [line("A", price="10.00"), line("B", price="9.99", date="2026-12-02")], po_lines=po) == {"A": ["R4"], "B": []}
    text = run(tmp_path)["invoices"][0]["details"][0]
    assert "9.996" in text and "= 10.00" not in text


# R3: "The other lines of an invoice held for any other reason (R3 on another line ...) do count"
def test_a_passing_line_of_an_r3_invoice_uses_up_its_receipt(tmp_path):
    po = [["P1", "V1", "ITEM", "100", "100.00", "18"], ["P1", "V1", "OTHER", "100", "100.00", "18"]]
    received = [("P1", "ITEM", 100), ("P1", "OTHER", 5)]
    result = pack(tmp_path, [line("A", qty=100), line("A", qty=10, item="OTHER"), line("B", qty=1)],
                  received=received, po_lines=po)
    assert result == {"A": ["R3"], "B": ["R3"]}  # A's ITEM line took all 100 received


# R7: "compared by its invoice_date in paid_history.csv (not paid_on)"; "only the later invoice is held"
def test_resend_uses_the_paid_invoice_date_not_paid_on(tmp_path):
    paid = [["V1", "OLD-1", "2026-11-20", "1180.00", "2026-12-01"]]
    assert pack(tmp_path, [line("A")], paid=paid) == {"A": []}  # A is dated 12-01, the day OLD-1 was paid


def test_only_the_later_of_two_same_invoices_is_held(tmp_path):
    assert pack(tmp_path, [line("A"), line("B")]) == {"A": [], "B": ["R7"]}


# R1: "a GST rate or amount of 0 is fine" (on a PO at 0%); blank rows are skipped; no invoice number = own invoice
def test_blank_rows_are_skipped_and_a_row_without_number_is_its_own_invoice(tmp_path):
    blank = [""] * 13
    result = run_rows(tmp_path, [line("A"), blank, line("", qty=1), blank])
    assert [(i["invoice_number"], i["reasons"]) for i in result["invoices"]] == [("A", []), ("", ["R1"])]


# Reference files: "a receipt for a PO line that does not exist is ignored, receipts with the same
# grn_number are simply added up"
def test_odd_receipts_are_not_errors(tmp_path):
    received = [("P1", "ITEM", 60), ("P9", "NOPE", 10)]
    files_ok = pack(tmp_path, [line("A", qty=100)], received=received + [("P1", "ITEM", 40)])
    assert files_ok == {"A": []}


def run_rows(tmp_path: Path, invoices) -> dict:
    pack(tmp_path, [line("SETUP")])  # writes the reference files
    (tmp_path / "invoices.csv").write_text("\n".join([HEADERS["invoices.csv"]] + [",".join(r) for r in invoices]) + "\n")
    return run(tmp_path)
