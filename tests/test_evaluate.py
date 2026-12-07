"""The test runner's scoring, without a model: a perfect answer passes, a wrong payment fails."""
import json
from pathlib import Path

import pytest

from prg import evaluate, rules, service
from prg.trueforge import TurnResult

BLIND = Path(__file__).parent / "blind"


@pytest.fixture(autouse=True)
def isolated_var(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "VAR", tmp_path)


def _perfect_run(case: Path, pay: bool = True):
    check = service.check_payment_pack(str(case))
    if pay and check.get("counts", {}).get("pay"):
        service.submit_payment_batch(check["run_id"], ["ALL_PAY"], check["payable_total"])
    if check["pack_status"] == "OK":
        text = service.write_payment_report(check["run_id"], {}, "")["report_markdown"]
    else:
        text = "Stopped: " + "; ".join(check["problems"])
    run_dir = service.VAR / "runs" / check["run_id"]
    return TurnResult(session_id="s", status="done", final_text=text), [run_dir]


@pytest.mark.parametrize("case", sorted(p for p in BLIND.iterdir() if p.is_dir()), ids=lambda p: p.name)
def test_a_perfect_answer_passes(case):
    turn, runs = _perfect_run(case)
    row = evaluate.score_case(case, turn, runs)
    assert row["passed"], row["notes"]


def test_not_paying_fails():
    case = BLIND / "01_normal_fresh_week_a"
    turn, runs = _perfect_run(case, pay=False)
    row = evaluate.score_case(case, turn, runs)
    assert not row["passed"] and not row["checks"]["payment"]
