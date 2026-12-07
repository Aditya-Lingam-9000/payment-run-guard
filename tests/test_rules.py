"""The rule engine must agree with the hand-worked answers in tests/cases/*/expected.json."""
import json
from decimal import Decimal
from pathlib import Path

import pytest

from prg.rules import normalise_invoice_number, parse_amount, parse_date, parse_rate, run

CASES = sorted(p for p in (Path(__file__).parent / "cases").iterdir() if p.is_dir())
BLIND = sorted(p for p in (Path(__file__).parent / "blind").iterdir() if p.is_dir())  # made by a separate judge-like author


@pytest.mark.parametrize("case", CASES + BLIND, ids=[f"{c.parent.name}/{c.name}" for c in CASES + BLIND])
def test_engine_matches_hand_worked_answer(case: Path):
    expected = json.loads((case / "expected.json").read_text())
    result = run(case)
    assert result["pack_status"] == expected["pack_status"], result.get("problems")
    got = {(r["vendor_id"], normalise_invoice_number(r["invoice_number"])): (r["decision"], sorted(r["reasons"]))
           for r in result["invoices"]}
    want = {(r["vendor_id"], normalise_invoice_number(r["invoice_number"])): (r["decision"], sorted(r["reasons"]))
            for r in expected["invoices"]}
    assert got == want
    assert result["payable_total"] == expected["payable_total"]
    assert result["held_total"] == expected["held_total"]
    assert sorted(result["bank_change_vendors"]) == sorted(expected["bank_change_vendors"])


def test_every_figure_has_a_source():
    for case in CASES:
        for inv in run(case)["invoices"]:
            assert inv["sources"] and inv["sources"][0].startswith("invoices.csv row ")
            assert len(inv["details"]) >= len(inv["reasons"])


def test_wrong_pack_shape_names_the_missing_column():
    result = run(Path(__file__).parent / "cases" / "11_wrong_pack_shape")
    assert any("qty_billed" in p for p in result["problems"])


@pytest.mark.parametrize("a,b", [("INV-0101", "inv101"), ("INV-0101", "INV/101"), ("DST/2025/0098", "dst-2025-98"),
                                 ("KF-INV-0101", "KF-INV-101"), ("SGP 0461", "SGP-461")])
def test_same_invoice_number(a, b):
    assert normalise_invoice_number(a) == normalise_invoice_number(b)


@pytest.mark.parametrize("a,b", [("INV-1010", "INV-101"), ("DST/2025/0098", "DST/2025/98/1"), ("A1", "B1")])
def test_different_invoice_number(a, b):
    assert normalise_invoice_number(a) != normalise_invoice_number(b)


@pytest.mark.parametrize("text,value", [("1,23,456.50", "123456.50"), ("₹ 4,720.00", "4720.00"), ("Rs. 10", "10"),
                                        ("INR 99.9", "99.9"), ("0.40", "0.40")])
def test_amounts(text, value):
    assert parse_amount(text) == Decimal(value)


@pytest.mark.parametrize("text", ["", "nine eighty", "-5", "1e3", "12.3.4", "NaN"])
def test_not_amounts(text):
    assert parse_amount(text) is None


@pytest.mark.parametrize("text", ["2026-12-01", "01-12-2026", "1/12/2026", "01.12.2026", "1-Dec-2026", "1 Dec 26",
                                  "01-December-2026", "2026/12/01", "2026.12.01", "01-12-26", "1/12/26",
                                  "2026-12-01 00:00:00", "01/12/2026 10:30", "01/12/2026 10:30 AM"])
def test_dates_day_first(text):
    assert parse_date(text).isoformat() == "2026-12-01"


@pytest.mark.parametrize("text", ["2026-02-30", "31/02/2026", "12/31/2026", "Dec 1 2026", "yesterday", ""])
def test_not_dates(text):
    assert parse_date(text) is None


def _as_spreadsheet_saved(src: Path, dst: Path, damage_account: bool = False) -> None:
    """Copy a pack the way Excel saves it: CRLF, day-first dates, title-case headers, optional E+ account."""
    import csv
    import shutil
    shutil.copytree(src, dst)
    for path in dst.glob("*.csv"):
        rows = list(csv.reader(path.open(newline="")))
        rows[0] = [h.replace("_", " ").title() for h in rows[0]]
        for row in rows[1:]:
            for i, v in enumerate(row):
                if len(v) == 10 and v[4] == "-" and v[7] == "-":
                    row[i] = f"{v[8:]}-{v[5:7]}-{v[:4]}"
        if damage_account and path.name == "invoices.csv":
            col = [h.lower() for h in rows[0]].index("bank account")
            rows[1][col] = "3.12346E+10"
        with path.open("w", newline="", encoding="cp1252") as f:
            csv.writer(f, lineterminator="\r\n").writerows(rows)


def test_spreadsheet_saved_pack_gives_the_same_answer(tmp_path):
    case = Path(__file__).parent / "cases" / "03_fraud_and_duplicates"
    _as_spreadsheet_saved(case, tmp_path / "pack")
    saved, original = run(tmp_path / "pack"), run(case)
    assert {**saved, "pack": ""} == {**original, "pack": ""}


def test_damaged_account_is_a_missing_field_not_a_bank_change(tmp_path):
    _as_spreadsheet_saved(Path(__file__).parent / "cases" / "01_clean_week", tmp_path / "pack", damage_account=True)
    result = run(tmp_path / "pack")
    first = result["invoices"][0]
    assert first["decision"] == "HOLD" and first["reasons"] == ["R1"]
    assert "spreadsheet" in first["details"][0]
    assert result["bank_change_vendors"] == []


@pytest.mark.parametrize("text,value", [("18", "18"), ("18%", "18"), ("5 %", "5"), ("0", "0")])
def test_gst_rate_may_be_a_percentage(text, value):
    assert parse_rate(text) == Decimal(value)


@pytest.mark.parametrize("a,b", [("KF_INV_101", "KF-INV-101"), ("KF#INV#101", "KF-INV-101"), ("KF–INV–101", "KF-INV-101")])
def test_any_punctuation_is_a_break(a, b):
    assert normalise_invoice_number(a) == normalise_invoice_number(b)
