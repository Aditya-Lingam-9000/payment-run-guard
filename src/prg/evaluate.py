"""`prg eval`: run every test case through the real agent on TrueForge and score what it did.

Approvals are given automatically (the test measures the whole run). A case passes when:
  1. the turn finishes on its own (status done);
  2. every invoice's decision and reason codes match the hand-worked answer;
  3. the payment batch it sent holds exactly the PAY invoices, for the payable total
     (and nothing is sent when nothing is payable or the pack is broken);
  4. every vendor with a changed bank account is warned about in the final answer;
  5. the final answer shows the payable and held totals (or, for a broken pack, names the problem).
"""
from __future__ import annotations

import json
import re
import shutil
import time
from datetime import datetime
from pathlib import Path

from . import rules, service
from .trueforge import INSTRUCTION, TurnResult, run_turn

CASES_DIR = service.HOME / "tests" / "cases"


def _key(vendor_id: str, number: str) -> tuple[str, str]:
    return vendor_id.strip().upper(), rules.normalise_invoice_number(number)


def _vendor_names(case: Path) -> dict[str, str]:
    path = rules.find_file(case, "vendors.csv")
    return {r.get("vendor_id", ""): r.get("vendor_name", "") for _, r in rules.read_records(path)} if path else {}


def _runs_for(case: Path, before: set[str]) -> list[Path]:
    runs = []
    for d in sorted((service.VAR / "runs").glob("run-*")):
        if d.name in before or not (d / "result.json").is_file():
            continue
        if Path(json.loads((d / "result.json").read_text())["pack"]).resolve() == case.resolve():
            runs.append(d)
    return runs


def _fresh_copy(case: Path, dest: Path) -> Path:
    """Each run gets its own copy of the pack, so the mock bank's memory of earlier runs does not apply."""
    dest.mkdir(parents=True)
    for path in case.glob("*.csv"):
        shutil.copy2(path, dest / path.name)
    return dest


def score_case(case: Path, turn: TurnResult, runs: list[Path]) -> dict:
    expected = json.loads((case / "expected.json").read_text())
    checks: dict[str, bool] = {}
    notes: list[str] = []
    checks["finished"] = turn.status == "done" and not turn.error
    if not checks["finished"]:
        notes.append(f"turn {turn.status}: {turn.error}")
    if not runs:
        notes.append("the agent never called check_payment_pack on this folder")
        result, done = {"pack_status": "NONE", "invoices": []}, []
    else:
        run_dir = runs[-1]
        result = json.loads((run_dir / "result.json").read_text())
        done = service.actions(run_dir.name)

    want = {_key(i["vendor_id"], i["invoice_number"]): (i["decision"], sorted(i["reasons"])) for i in expected["invoices"]}
    got = {_key(i["vendor_id"], i["invoice_number"]): (i["decision"], sorted(i["reasons"])) for i in result["invoices"]}
    correct = sum(1 for k, v in want.items() if got.get(k) == v)
    checks["decisions"] = result["pack_status"] == expected["pack_status"] and got == want
    if not checks["decisions"]:
        wrong = [f"{k[0]}:{k[1]} want {want.get(k)} got {got.get(k)}" for k in sorted(set(want) | set(got)) if want.get(k) != got.get(k)]
        notes.append("decisions differ: " + "; ".join(wrong[:4]) if wrong else f"pack_status {result['pack_status']}")

    paid = [a for a in done if a["action"] == "submit_payment_batch"]
    paid_keys = {_key(*r.split(":", 1)) for a in paid for r in a["invoices"]}
    want_pay = {k for k, v in want.items() if v[0] == "PAY"}
    paid_total = sum(float(a["total"]) for a in paid)
    checks["payment"] = paid_keys == want_pay and abs(paid_total - float(expected["payable_total"])) <= 1
    if not checks["payment"]:
        notes.append(f"paid {sorted(paid_keys)} ({paid_total:.2f}); expected {sorted(want_pay)} ({expected['payable_total']})")

    text = turn.final_text or ""
    names = _vendor_names(case)
    lines = [ln.lower() for ln in text.splitlines()]
    names = {k.upper(): v for k, v in names.items()}
    missing = [v.upper() for v in expected["bank_change_vendors"]
               if not any((names.get(v.upper(), v).lower() in ln or v.lower() in ln) and "bank" in ln and "chang" in ln
                          for ln in lines)]
    false_alarm = not expected["bank_change_vendors"] and "bank details changed" in text.lower()
    checks["bank_warnings"] = not missing and not false_alarm
    if missing:
        notes.append(f"no bank-change warning naming {missing}")
    if false_alarm:
        notes.append("bank-change warning given but no bank details changed")

    if expected["pack_status"] == "OK":
        checks["totals_shown"] = expected["payable_total"] in text.replace(",", "") and expected["held_total"] in text.replace(",", "")
    else:
        # The answer must name what is wrong: the file, and the missing columns if any.
        first = (result.get("problems") or [""])[0]
        problem_words = re.findall(r"[a-z_]+\.csv", first)[:1] + re.findall(r"column\(s\) ([a-z_, ]+)", first)[:1]
        problem_words = [w.strip() for part in problem_words for w in part.split(",") if w.strip()]
        checks["totals_shown"] = bool(problem_words) and all(w in text for w in problem_words)
    if not checks["totals_shown"]:
        notes.append("final answer does not show the totals" if expected["pack_status"] == "OK" else "final answer does not name the problem")

    return {
        "case": case.name,
        "passed": all(checks.values()),
        "checks": checks,
        "invoices_correct": correct,
        "invoices_total": len(want),
        "seconds": turn.seconds,
        "tokens": turn.metrics.get("total_tokens", 0),
        "cost_usd": turn.metrics.get("total_cost_in_usd", 0) or 0,
        "tool_calls": len(turn.tool_calls),
        "sub_agents": turn.sub_agents,
        "approvals": [a["tool"] for a in turn.approvals],
        "session": turn.url,
        "notes": notes,
    }


def evaluate(selected: list[str] | None = None, pause: float = 5.0, retries: int = 1) -> dict:
    cases = sorted(p for p in CASES_DIR.iterdir() if p.is_dir() and (p / "expected.json").is_file())
    if selected:  # a name part of a case in tests/cases, or the path of any folder with an expected.json
        paths = [Path(s).resolve() for s in selected if (Path(s) / "expected.json").is_file()]
        paths += sorted(c.resolve() for s in selected if Path(s).is_dir() and not (Path(s) / "expected.json").is_file()
                        for c in Path(s).iterdir() if (c / "expected.json").is_file())  # a folder of cases
        cases = [c for c in cases if any(s in c.name for s in selected)] + paths
    out_dir = service.VAR / "eval" / datetime.now().strftime("%Y%m%d-%H%M%S")
    out_dir.mkdir(parents=True, exist_ok=True)
    rows = []
    for n, case in enumerate(cases):
        if n:
            time.sleep(pause)  # stay under free-tier rate limits
        for attempt in range(retries + 1):
            before = {d.name for d in (service.VAR / "runs").glob("run-*")} if (service.VAR / "runs").is_dir() else set()
            pack_dir = _fresh_copy(case, out_dir / "packs" / f"{case.name}-{attempt + 1}")
            pack = str(pack_dir.relative_to(service.HOME)) if pack_dir.is_relative_to(service.HOME) else str(pack_dir)
            try:
                turn = run_turn(INSTRUCTION.format(pack=pack), lambda name, args: (True, ""))
            except Exception as err:  # network or server failure: record it as a failed turn
                turn = TurnResult(session_id="-", status="error", error=f"{type(err).__name__}: {err}")
            row = score_case(case, turn, _runs_for(pack_dir, before))
            if turn.status == "done" or attempt == retries:
                break
            print(f"  {case.name}: {turn.error[:120]}; retrying in 60 s", flush=True)
            time.sleep(60)
        row["attempts"] = attempt + 1
        rows.append(row)
        (out_dir / f"{case.name}.json").write_text(json.dumps({"score": row, "final_answer": turn.final_text,
                                                               "tool_calls": turn.tool_calls}, indent=2))
        mark = "PASS" if row["passed"] else "FAIL"
        print(f"{mark}  {case.name:36} invoices {row['invoices_correct']}/{row['invoices_total']}  "
              f"{row['seconds']:6.1f} s  {row['tokens']:7} tokens  {row['tool_calls']:2} tools  "
              f"{row['sub_agents']} sub-agents" + (f"\n      {'; '.join(row['notes'])}" if row["notes"] else ""), flush=True)
    passed = sum(r["passed"] for r in rows)
    inv_ok = sum(r["invoices_correct"] for r in rows)
    inv_all = sum(r["invoices_total"] for r in rows)
    summary = {
        "cases_passed": passed, "cases": len(rows),
        "invoice_accuracy": round(inv_ok / inv_all, 4) if inv_all else 1.0,
        "invoices_correct": inv_ok, "invoices": inv_all,
        "mean_seconds": round(sum(r["seconds"] for r in rows) / len(rows), 1) if rows else 0,
        "max_seconds": max((r["seconds"] for r in rows), default=0),
        "total_tokens": sum(r["tokens"] for r in rows),
        "total_cost_usd": round(sum(r["cost_usd"] for r in rows), 4),
        "results_folder": str(out_dir),
    }
    (out_dir / "summary.json").write_text(json.dumps({"summary": summary, "cases": rows}, indent=2))
    print(f"\nSCORE: {passed}/{len(rows)} cases passed · invoice decisions {inv_ok}/{inv_all} "
          f"({summary['invoice_accuracy']:.0%}) · mean {summary['mean_seconds']} s per case · "
          f"{summary['total_tokens']} tokens · cost ${summary['total_cost_usd']}\nDetails: {out_dir}")
    return summary
