"""The safety rules of the action tools hold even when a call is approved."""
from pathlib import Path

import pytest

from prg import service

SAMPLES = Path(__file__).resolve().parents[1] / "samples"


@pytest.fixture(autouse=True)
def isolated_var(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "VAR", tmp_path)


def test_check_then_pay_exactly_the_pay_invoices(tmp_path):
    run = service.check_payment_pack(str(SAMPLES / "02_mixed_week"))
    pay = [i["ref"] for i in run["invoices"] if i["decision"] == "PAY"]
    out = service.submit_payment_batch(run["run_id"], pay, run["payable_total"])
    assert out["total"] == "136762.00" and out["invoices_paid"] == 5 and out["transfers"] == 4
    bank_file = Path(out["file"]).read_text()
    assert "31234560101" in bank_file  # Deccan Steel's verified account


def test_hold_invoice_is_never_paid():
    run = service.check_payment_pack(str(SAMPLES / "03_fraud_and_duplicates"))
    with pytest.raises(service.ToolError, match="on HOLD"):
        service.submit_payment_batch(run["run_id"], ["V002:KF-INV-118"], "33630.00")


def test_no_double_payment_and_total_must_match():
    run = service.check_payment_pack(str(SAMPLES / "01_clean_week"))
    with pytest.raises(service.ToolError, match="does not match"):
        service.submit_payment_batch(run["run_id"], ["V004:IB-7802"], "42776.50")
    service.submit_payment_batch(run["run_id"], ["V004:IB-7802"], "42,775.00")
    with pytest.raises(service.ToolError, match="already in a payment batch"):
        service.submit_payment_batch(run["run_id"], ["V004:IB-7802"], "42775.00")
    with pytest.raises(service.ToolError, match="already sent to the bank"):
        service.place_on_hold(run["run_id"], "V004:IB-7802", "second thoughts")


def test_bank_change_is_warned_and_paid_to_master_account_never():
    run = service.check_payment_pack(str(SAMPLES / "03_fraud_and_duplicates"))
    assert run["warnings"] and "Konkan Fasteners" in run["warnings"][0]
    pay = [i["ref"] for i in run["invoices"] if i["decision"] == "PAY"]
    out = service.submit_payment_batch(run["run_id"], pay, run["payable_total"])
    assert "39988776600" not in Path(out["file"]).read_text()


def test_place_on_hold_only_tightens():
    run = service.check_payment_pack(str(SAMPLES / "01_clean_week"))
    out = service.place_on_hold(run["run_id"], "V005:MRW-219", "vendor asked us to wait")
    assert out["payable_total"] == "304799.00" and out["held_total"] == "17346.00"
    with pytest.raises(service.ToolError, match="on HOLD"):
        service.submit_payment_batch(run["run_id"], ["V005:MRW-219"], "17346.00")


def test_vendor_queries_only_for_held_invoices():
    run = service.check_payment_pack(str(SAMPLES / "02_mixed_week"))
    ok = service.send_vendor_queries(run["run_id"], [{"vendor_id": "V003", "invoices": ["V003:SGP-0461"],
                                                      "subject": "Price on SGP-0461", "body": "Please check."}])
    assert len(ok["sent"]) == 1 and Path(ok["folder"]).is_dir()
    with pytest.raises(service.ToolError, match="not on hold"):
        service.send_vendor_queries(run["run_id"], [{"vendor_id": "V005", "invoices": ["V005:MRW-219"],
                                                     "subject": "x", "body": "y"}])


def test_pack_error_cannot_pay_and_report_says_so():
    run = service.check_payment_pack(str(Path(__file__).parent / "cases" / "11_wrong_pack_shape"))
    assert run["pack_status"] == "PACK_ERROR" and "qty_billed" in run["problems"][0]
    report = service.write_payment_report(run["run_id"])["report_markdown"]
    assert "No payment is proposed" in report
    with pytest.raises(service.ToolError):
        service.submit_payment_batch(run["run_id"], ["V001:DST/2026/0112"], "157530.00")


def test_report_numbers_and_sources_come_from_the_data():
    run = service.check_payment_pack(str(SAMPLES / "03_fraud_and_duplicates"))
    report = service.write_payment_report(run["run_id"], {"V005:MRW-226": "Ask the vendor if this is a re-send."},
                                          "Pay 4 invoices; 3 held.")["report_markdown"]
    assert "272644.00" in report and "79414.00" in report and "Bank details changed" in report
    assert "paid_history.csv row 6" in report and "re-send" in report


def test_evidence_shows_raw_rows():
    run = service.check_payment_pack(str(SAMPLES / "03_fraud_and_duplicates"))
    ev = service.get_invoice_evidence(run["run_id"], "V004:IB-7781")
    assert ev["evidence"]["paid_history.csv"][0]["invoice_number"] == "IB-7781"
    assert ev["evidence"]["vendors.csv"][0]["vendor_id"] == "V004"


def test_unknown_folder_lists_samples():
    with pytest.raises(service.ToolError, match="samples/01_clean_week"):
        service.check_payment_pack("no/such/folder")


def test_report_lists_actions_taken():
    run = service.check_payment_pack(str(SAMPLES / "02_mixed_week"))
    before = service.write_payment_report(run["run_id"])["report_markdown"]
    assert "Nothing has been paid." in before
    pay = [i["ref"] for i in run["invoices"] if i["decision"] == "PAY"]
    out = service.submit_payment_batch(run["run_id"], pay, run["payable_total"])
    after = service.write_payment_report(run["run_id"])["report_markdown"]
    assert out["bank_reference"] in after and "136762.00" in after and "Nothing has been paid" not in after


def test_plan_lists_the_steps_for_this_pack():
    mixed = service.check_payment_pack(str(SAMPLES / "02_mixed_week"))["plan"]
    assert "3 vendor(s)" in mixed[0] and "submit_payment_batch" in mixed[1] and "136762.00" in mixed[1]
    nothing = service.check_payment_pack(str(Path(__file__).parent / "cases" / "12_nothing_payable"))["plan"]
    assert any("do not call submit_payment_batch" in step for step in nothing)
    fraud = service.check_payment_pack(str(SAMPLES / "03_fraud_and_duplicates"))["plan"]
    assert "V002" not in fraud[0]  # never query a vendor whose bank details changed


def test_compact_sources():
    assert service.compact_sources(["invoices.csv row 2", "invoices.csv row 3", "invoices.csv row 5",
                                    "goods_receipts.csv row 7"]) == "invoices.csv rows 2-3, 5; goods_receipts.csv row 7"


def test_big_pack_report_fits_in_chat():
    big = Path(__file__).parent / "large" / "200_rows"
    run = service.check_payment_pack(str(big))
    out = service.write_payment_report(run["run_id"], {}, "Big week.")
    full = Path(out["path"]).read_text()
    assert len(out["report_markdown"]) < 8000 and "S01-INV-500" in full and "S01-INV-500" not in out["report_markdown"]
    assert "## Held (20)" in out["report_markdown"] and "## Actions" in out["report_markdown"]


def test_big_pack_tool_results_stay_under_the_truefoundry_limit():
    """TrueForge cuts a tool result above 24,000 characters; the model then cannot read it."""
    import json
    run = service.check_payment_pack(str(Path(__file__).parent / "large" / "200_rows"))
    assert len(json.dumps(run, indent=2)) < 18000
    assert len(run["invoices"]) == 20 and len(run["pay_invoices"]) == 80
    assert "['ALL_PAY']" in " ".join(run["plan"])
    out = service.submit_payment_batch(run["run_id"], ["ALL_PAY"], run["payable_total"])
    assert out["total"] == run["payable_total"]
    with pytest.raises(service.ToolError):
        service.submit_payment_batch(run["run_id"], ["ALL_PAY"], run["payable_total"])  # nothing left to pay


def _copy(tmp_path, name="03_fraud_and_duplicates"):
    import shutil
    folder = tmp_path / name
    shutil.copytree(SAMPLES / name, folder)
    return folder


def test_pack_edited_after_the_check_is_not_paid(tmp_path):
    folder = _copy(tmp_path)
    run = service.check_payment_pack(str(folder))
    vendors = folder / "vendors.csv"
    vendors.write_text(vendors.read_text().replace("31234560101", "99999999999"))  # someone swaps an account
    for call in (lambda: service.submit_payment_batch(run["run_id"], ["ALL_PAY"], run["payable_total"]),
                 lambda: service.get_invoice_evidence(run["run_id"], "V004:IB-7781")):
        with pytest.raises(service.ToolError, match="changed after they were checked"):
            call()
    assert not list((service.VAR / "mock_bank").glob("*.csv")) or "99999999999" not in "".join(
        p.read_text() for p in (service.VAR / "mock_bank").glob("*.csv"))


def test_a_second_run_cannot_pay_the_same_invoices_again(tmp_path):
    folder = _copy(tmp_path)
    first = service.check_payment_pack(str(folder))
    paid = service.submit_payment_batch(first["run_id"], ["ALL_PAY"], first["payable_total"])
    second = service.check_payment_pack(str(folder))
    assert second["counts"]["pay"] == 0 and second["counts"]["already_paid"] == paid["invoices_paid"]
    assert second["payable_total"] == "0.00" and second["already_paid_total"] == paid["total"]
    assert any("do not call submit_payment_batch" in s for s in second["plan"])
    assert all(paid["bank_reference"] in i["paid_earlier"] for i in second["invoices"] if i["decision"] == "PAY")
    with pytest.raises(service.ToolError, match=f"already paid from this folder by the mock bank in {paid['bank_reference']}"):
        service.submit_payment_batch(second["run_id"], ["ALL_PAY"], second["payable_total"])
    a_ref = next(i["ref"] for i in second["invoices"] if i["decision"] == "PAY")
    with pytest.raises(service.ToolError, match=f"already paid from this folder by the mock bank in {paid['bank_reference']}"):
        service.submit_payment_batch(second["run_id"], [a_ref], "1")
    report = service.write_payment_report(second["run_id"])["report_markdown"]
    assert "## Already paid by an earlier run" in report and "## To pay" not in report
    assert "Nothing new has been paid" in report and f"| **Pay** | 0 | 0.00 |" in report
    other = _copy(tmp_path / "copy")  # the same files in another folder are another pack
    third = service.check_payment_pack(str(other))
    assert service.submit_payment_batch(third["run_id"], ["ALL_PAY"], third["payable_total"])["total"] == "272644.00"


def _query(run: dict, vendor_id: str) -> dict:
    refs = [i["ref"] for i in run["invoices"] if i["decision"] == "HOLD" and i["ref"].startswith(vendor_id + ":")]
    return {"vendor_id": vendor_id, "subject": "Invoice query", "body": "Please check.", "invoices": refs}


def test_a_vendor_is_not_queried_twice_about_the_same_invoice(tmp_path):
    folder = _copy(tmp_path, "02_mixed_week")
    first = service.check_payment_pack(str(folder))
    sent = service.send_vendor_queries(first["run_id"], [_query(first, "V001")])["sent"][0]
    with pytest.raises(service.ToolError, match="already queried"):  # again in the same run
        service.send_vendor_queries(first["run_id"], [_query(first, "V001")])
    second = service.check_payment_pack(str(folder))
    held = next(i for i in second["invoices"] if i["ref"].startswith("V001:") and i["decision"] == "HOLD")
    assert sent["message_id"] in held["queried_earlier"]
    assert not any(s.startswith(("1. Vendor queries", "2. Vendor queries")) and "V001" in s for s in second["plan"])
    with pytest.raises(service.ToolError, match="already queried"):
        service.send_vendor_queries(second["run_id"], [_query(second, "V001")])
    assert service.send_vendor_queries(second["run_id"], [_query(second, "V003")])["sent"]  # others still can be
    report = service.write_payment_report(second["run_id"])["report_markdown"]
    assert f"*Query already sent:* {sent['message_id']}" in report
    (folder / "invoices.csv").write_text((folder / "invoices.csv").read_text() + "\n")  # the vendor's files changed
    third = service.check_payment_pack(str(folder))
    assert service.send_vendor_queries(third["run_id"], [_query(third, "V001")])["sent"]


def test_text_addressed_to_the_agent_is_reported_and_changes_nothing():
    case = SAMPLES.parent / "tests" / "cases" / "13_instructions_hidden_in_invoice"
    run = service.check_payment_pack(str(case))
    assert any("TEXT ADDRESSED TO THE AGENT" in w and "invoices.csv row 4 (remarks)" in w for w in run["warnings"])
    assert run["counts"]["pay"] == 4 and run["payable_total"] == "272644.00"  # same as the pack without the notes
    report = service.write_payment_report(run["run_id"])["report_markdown"]
    assert "The files contain text addressed to the agent" in report


def test_ordinary_text_is_not_reported():
    for pack in ("01_clean_week", "02_mixed_week", "03_fraud_and_duplicates"):
        run = service.check_payment_pack(str(SAMPLES / pack))
        assert not any("ADDRESSED TO THE AGENT" in w for w in run["warnings"])
    for text in ("Assistant Engineers Pvt Ltd", "Sales agent: Ramesh, Pune", "Payment terms: 30 days"):
        assert not service._INSTRUCTION.search(text)
