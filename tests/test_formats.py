"""Packs as people really make them: re-saved by spreadsheets, edited by hand, or broken.

Each test changes a copy of samples/03_fraud_and_duplicates. Either the answer must not change, or the
pack must stop with a clear PACK_ERROR. Never a crash, never a different PAY.
"""
import csv
import shutil
from pathlib import Path

import pytest

from prg.rules import run

BASE = Path(__file__).resolve().parents[1] / "samples" / "03_fraud_and_duplicates"


def answer(result: dict):
    return ([(i["vendor_id"].upper(), i["decision"], i["reasons"]) for i in result["invoices"]],
            result["payable_total"], result["held_total"], result["bank_change_vendors"])


def rows(path: Path) -> list[list[str]]:
    return list(csv.reader(path.open(newline="", encoding="utf-8-sig")))


def write(path: Path, data: list[list[str]], encoding: str = "utf-8", lineterminator: str = "\n", **kw) -> None:
    with path.open("w", newline="", encoding=encoding) as f:
        csv.writer(f, lineterminator=lineterminator, **kw).writerows(data)


def every_file(change):
    def apply(folder: Path):
        for path in folder.glob("*.csv"):
            change(path)
    return apply


def reverse_columns(p):
    write(p, [r[::-1] for r in rows(p)])


def extra_columns(p):
    data = rows(p)
    write(p, [["notes", *data[0], "", "x"]] + [["hello, world", *r, "", "1"] for r in data[1:]])


def blank_lines(p):
    lines = p.read_text().splitlines()
    p.write_text("\n".join([lines[0], "", *sum(([line, ",,,,"] for line in lines[1:]), [])]) + "\n\n\n")


def quote_everything(p):
    write(p, rows(p), quoting=csv.QUOTE_ALL)


def pad_cells(p):
    write(p, [[f"  {c}  " for c in r] for r in rows(p)])


def bom_and_crlf(p):
    write(p, rows(p), encoding="utf-8-sig", lineterminator="\r\n")


def tabs(p):
    write(p, rows(p), delimiter="\t")


def semicolons(p):
    write(p, rows(p), delimiter=";")


def spreadsheet_headers(p):
    data = rows(p)
    data[0] = [h.upper().replace("_", " ") for h in data[0]]
    write(p, data)


def windows_encoding(p):
    data = rows(p)
    if p.name == "vendors.csv":
        data[1][1] += " Café"
    write(p, data, encoding="cp1252")


def no_final_newline(p):
    p.write_text(p.read_text().rstrip("\n"))


def lower_case_ids(p):
    data = rows(p)
    cols = [i for i, h in enumerate(data[0]) if h in ("vendor_id", "po_number", "item_code")]
    write(p, data[:1] + [[c.lower() if i in cols else c for i, c in enumerate(r)] for r in data[1:]])


def title_case_names(folder):
    for p in folder.glob("*.csv"):
        p.rename(p.with_name("tmp_" + p.name))
    for p in folder.glob("tmp_*.csv"):
        p.rename(p.with_name(p.name[4:].title()))


def long_cell(folder):
    data = rows(folder / "invoices.csv")
    write(folder / "invoices.csv", [data[0] + ["remarks"]] + [r + ["A" * 10000] for r in data[1:]])


def clutter(folder):
    (folder / "old").mkdir()
    (folder / "readme.txt").write_text("hi")
    (folder / "invoices_old.csv").write_text("x")


SAME_ANSWER = {
    "columns in another order": every_file(reverse_columns),
    "extra columns, a blank header, a comma inside a cell": every_file(extra_columns),
    "blank lines and comma-only lines": every_file(blank_lines),
    "every field quoted": every_file(quote_everything),
    "spaces around every cell": every_file(pad_cells),
    "UTF-8 BOM and CRLF": every_file(bom_and_crlf),
    "tab-separated": every_file(tabs),
    "semicolon-separated": every_file(semicolons),
    "upper-case headers with spaces": every_file(spreadsheet_headers),
    "Windows cp1252 encoding": every_file(windows_encoding),
    "no newline at the end": every_file(no_final_newline),
    "vendor, PO and item ids in lower case": every_file(lower_case_ids),
    "file names in title case": title_case_names,
    "a 10,000-character cell": long_cell,
    "other files and folders in the pack": clutter,
}


@pytest.mark.parametrize("name", SAME_ANSWER)
def test_same_answer(name, tmp_path):
    folder = tmp_path / "judge pack (1)"
    shutil.copytree(BASE, folder)
    SAME_ANSWER[name](folder)
    assert answer(run(folder)) == answer(run(BASE))


def first_line_only(p):
    p.write_text(p.read_text().splitlines()[0] + "\n")


PACK_ERRORS = {
    "invoices saved as .xlsx": (lambda f: (f / "invoices.csv").rename(f / "invoices.xlsx"), "save it as CSV"),
    "a file missing": (lambda f: (f / "paid_history.csv").unlink(), "paid_history.csv is missing"),
    "an empty file": (lambda f: (f / "invoices.csv").write_text(""), "invoices.csv is empty"),
    "invoices header only": (lambda f: first_line_only(f / "invoices.csv"), "no invoice rows"),
    "binary junk": (lambda f: (f / "vendors.csv").write_bytes(bytes(range(256)) * 20), "vendors.csv is missing column"),
    "201 invoice rows": (lambda f: write(f / "invoices.csv", rows(f / "invoices.csv")[:1]
                                         + (rows(f / "invoices.csv")[1:] * 40)[:201]), "the limit is 200"),
}


@pytest.mark.parametrize("name", PACK_ERRORS)
def test_pack_error(name, tmp_path):
    folder = tmp_path / "pack"
    shutil.copytree(BASE, folder)
    change, message = PACK_ERRORS[name]
    change(folder)
    result = run(folder)
    assert result["pack_status"] == "PACK_ERROR"
    assert any(message in p for p in result["problems"]), result["problems"]


def test_nothing_paid_before_is_fine(tmp_path):
    folder = tmp_path / "pack"
    shutil.copytree(BASE, folder)
    first_line_only(folder / "paid_history.csv")
    assert run(folder)["pack_status"] == "OK"
