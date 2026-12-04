"""The rule engine must agree with the hand-worked answers in tests/cases/*/expected.json."""
import json
from decimal import Decimal
from pathlib import Path

import pytest

from prg.rules import normalise_invoice_number, parse_amount, parse_date, run

CASES = sorted(p for p in (Path(__file__).parent / "cases").iterdir() if p.is_dir())


@pytest.mark.parametrize("case", CASES, ids=[c.name for c in CASES])
def test_engine_matches_hand_worked_answer(case: Path):
    expected = json.loads((case / "expected.json").read_text())
    result = run(case)
    assert result["pack_status"] == expected["pack_status"], result.get("problems")
    got = {(r["vendor_id"], normalise_invoice_number(r["invoice_number"])): (r["decision"], r["reasons"])
           for r in result["invoices"]}
    want = {(r["vendor_id"], normalise_invoice_number(r["invoice_number"])): (r["decision"], r["reasons"])
            for r in expected["invoices"]}
    assert got == want
    assert result["payable_total"] == expected["payable_total"]
    assert result["held_total"] == expected["held_total"]
    assert result["bank_change_vendors"] == expected["bank_change_vendors"]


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


def test_dates():
    assert parse_date("2026-12-01").isoformat() == "2026-12-01"
    assert parse_date("01/12/2026") is None
    assert parse_date("2026-02-30") is None
