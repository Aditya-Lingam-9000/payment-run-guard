"""Differential fuzzing: random packs through the engine (prg.rules.run) and the independent
implementation (tests/fuzz/reference_rules.py). Any difference is a bug in one of them, or a rule the
rubric does not state clearly.

    uv run python tests/fuzz/fuzz.py 2000 1      # 2000 packs from seed 1; differing packs go to var/fuzz_fail/
"""
import csv
import json
import random
import sys
import tempfile
from collections import Counter
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from reference_rules import reference_run  # noqa: E402

from prg.rules import normalise_invoice_number, run  # noqa: E402

HEAD = {
    "vendors.csv": ["vendor_id", "vendor_name", "bank_account", "ifsc"],
    "purchase_orders.csv": ["po_number", "vendor_id", "item_code", "qty_ordered", "unit_price", "gst_rate"],
    "goods_receipts.csv": ["grn_number", "po_number", "item_code", "qty_received", "received_date"],
    "paid_history.csv": ["vendor_id", "invoice_number", "invoice_date", "total_amount", "paid_on"],
    "invoices.csv": ["invoice_number", "vendor_id", "invoice_date", "po_number", "item_code", "qty_billed",
                     "unit_price", "taxable_value", "gst_rate", "gst_amount", "total_amount", "bank_account", "ifsc"],
}
C = Decimal("0.01")
DATES = ["2026-12-01", "2026-12-02", "2026-12-03"]


def money(x):
    return str(Decimal(x).quantize(C))


def make_pack(rng: random.Random, folder: Path, mutation_rate: float) -> list[str]:
    applied = []
    vendors = []
    for v in range(1, rng.randint(2, 5) + 1):
        vendors.append([f"V{v:03d}", f"Vendor {v}", str(rng.randrange(3 * 10**10, 9 * 10**10)), f"MOCK0BANK{v:02d}"])
    po_lines, grns = [], []
    for n in range(rng.randint(2, 7)):
        vendor = rng.choice(vendors)
        po = f"PO-{100 + n}"
        for item in rng.sample(["A1", "B2", "C3", "D4"], rng.randint(1, 3)):
            price = Decimal(rng.choice(["4.50", "72.00", "410.00", "1.20", "185.25", "99.99", "1000"]))
            rate = rng.choice([0, 5, 12, 18, 28])
            po_lines.append([po, vendor[0], item, str(rng.randint(10, 500)), str(price), str(rate)])
            generous = rng.random() < 0.6
            for _ in range(rng.choice([1, 1, 2]) if generous else rng.choice([0, 1, 1, 2])):
                grns.append([f"GRN-{len(grns) + 1}", po, item, str(rng.randint(150, 400) if generous else rng.randint(5, 200)),
                             "2026-11-28"])
    paid = []
    for n in range(rng.randint(0, 4)):
        v = rng.choice(vendors)
        paid.append([v[0], f"P-{n + 1:04d}", rng.choice(DATES), money(rng.randint(100, 50000)), "2026-11-30"])

    invoices = []
    by_vendor = {}
    for line in po_lines:
        by_vendor.setdefault(line[1], []).append(line)
    numbers = []
    for n in range(rng.randint(2, 12)):
        vid = rng.choice([v for v in by_vendor])
        vendor = next(v for v in vendors if v[0] == vid)
        number = f"{vid[-1]}-INV-{n + 1:03d}"
        date = rng.choice(DATES)
        for line in rng.sample(by_vendor[vid], min(len(by_vendor[vid]), rng.randint(1, 3))):
            q = Decimal(rng.randint(1, 150))
            p = Decimal(line[4])
            t = (q * p).quantize(C)
            g = (t * Decimal(line[5]) / 100).quantize(C)
            invoices.append([number, vid, date, line[0], line[2], str(q), str(p), str(t), line[5], str(g), str(t + g),
                             vendor[2], vendor[3]])
        numbers.append((vid, number))

    # mutations, each on a random line
    def pick():
        return rng.choice(invoices)

    mutations = {
        "blank": lambda r: r.__setitem__(rng.choice([5, 6, 7, 9, 10, 11, 2]), ""),
        "text_number": lambda r: r.__setitem__(rng.choice([5, 6, 7]), "ten"),
        "price_up": lambda r: r.__setitem__(6, str((Decimal(r[6]) * Decimal(rng.choice(["1.02", "1.021", "1.05", "1.0199"]))).quantize(C))),
        "math_off": lambda r: r.__setitem__(rng.choice([7, 9, 10]), str(Decimal(r[rng.choice([7, 9, 10])] or 0) + Decimal(rng.choice(["1.00", "1.01", "0.99", "-1.01", "5", "-0.5"])))),
        "rate": lambda r: r.__setitem__(8, rng.choice(["0", "5", "12", "18", "28"])),
        "unknown_po": lambda r: r.__setitem__(3, "PO-999"),
        "unknown_item": lambda r: r.__setitem__(4, "ZZ9"),
        "other_vendor_po": lambda r: r.__setitem__(3, rng.choice(po_lines)[0]),
        "unknown_vendor": lambda r: r.__setitem__(1, "V999"),
        "bank": lambda r: r.__setitem__(11, "39988776600"),
        "ifsc": lambda r: r.__setitem__(12, "MOCK0EVIL99"),
        "spaces_in_account": lambda r: r.__setitem__(11, r[11][:4] + " " + r[11][4:]),
        "lower_ifsc": lambda r: r.__setitem__(12, r[12].lower()),
        "negative": lambda r: r.__setitem__(rng.choice([5, 10]), "-" + r[rng.choice([5, 10])].lstrip("-")),
        "bad_date": lambda r: r.__setitem__(2, rng.choice(["2026-02-30", "31/02/2026", "soon"])),
        "day_first_date": lambda r: r.__setitem__(2, r[2][8:] + "-" + r[2][5:7] + "-" + r[2][:4]),
        "zero_qty": lambda r: r.__setitem__(5, "0"),
        "qty_up": lambda r: r.__setitem__(5, str(Decimal(r[5] or 1) + rng.randint(50, 300))),
        "commas_rupee": lambda r: r.__setitem__(10, "₹ " + f"{Decimal(r[10] or 0):,}"),
        "lower_ids": lambda r: [r.__setitem__(i, r[i].lower()) for i in (1, 3, 4)],
    }
    for _ in range(rng.randint(0, 6) if rng.random() < mutation_rate else 0):
        name = rng.choice(list(mutations))
        try:
            mutations[name](pick())
            applied.append(name)
        except Exception:
            pass
    # invoice-level mutations
    if paid and rng.random() < 0.3:  # already paid, spelt differently
        p = rng.choice(paid)
        r = next((r for r in invoices if r[1] == p[0]), None)
        if r:
            old = r[0]
            for x in invoices:
                if x[0] == old and x[1] == r[1]:
                    x[0] = rng.choice([p[1].lower(), p[1].replace("-", "/"), p[1].replace("-0", " ")])
            applied.append("paid_dup")
    if paid and rng.random() < 0.25:  # re-sent: same vendor, date, total as paid
        p = rng.choice(paid)
        vendor = next(v for v in vendors if v[0] == p[0])
        line = next((l for l in po_lines if l[1] == p[0]), None)
        if line:
            t = Decimal(p[3])
            invoices.append([f"RS-{rng.randint(1, 99)}", p[0], p[2], line[0], line[2], "1", money(t), money(t), "0", "0.00",
                             money(t + Decimal(rng.choice(["0", "0.50", "1.00", "1.01"]))), vendor[2], vendor[3]])
            applied.append("resend")
    if rng.random() < 0.2:  # an exact copy of an earlier invoice later in the pack
        num = rng.choice(numbers)
        invoices += [list(r) for r in invoices if (r[1], r[0]) == num]
        applied.append("copy_in_pack")
    if rng.random() < 0.15:  # the same number on one invoice written two ways
        num = rng.choice(numbers)
        rows = [r for r in invoices if (r[1], r[0]) == num]
        if len(rows) > 1:
            rows[1][0] = rows[1][0].lower()
            applied.append("mixed_spelling")
    rng.shuffle(invoices) if rng.random() < 0.3 else None
    if rng.random() < 0.08:  # broken reference files: the whole pack must be an error
        kind = rng.choice(["damaged_vendor_account", "dup_vendor", "blank_po_price", "text_grn_qty", "bad_paid_date",
                           "too_many_rows"])
        if kind == "damaged_vendor_account":
            vendors[0][2] = "3.27407E+10"
        elif kind == "dup_vendor":
            vendors.append(list(vendors[0]))
        elif kind == "blank_po_price":
            po_lines[0][4] = ""
        elif kind == "text_grn_qty" and grns:
            grns[0][3] = "many"
        elif kind == "bad_paid_date" and paid:
            paid[0][2] = "2026-13-01"
        elif kind == "too_many_rows":
            invoices.extend([list(invoices[0]) for _ in range(201)])
        applied.append("ref_" + kind)
    files = {"vendors.csv": vendors, "purchase_orders.csv": po_lines, "goods_receipts.csv": grns,
             "paid_history.csv": paid, "invoices.csv": invoices}
    for name, rows in files.items():
        with (folder / name).open("w", newline="") as f:
            csv.writer(f, lineterminator="\n").writerows([HEAD[name]] + rows)
    return applied


def signature(r: dict):
    if r["pack_status"] != "OK":
        return {"pack_status": r["pack_status"]}
    return {
        "pack_status": "OK",
        "invoices": sorted((i["vendor_id"].upper(), normalise_invoice_number(i["invoice_number"]), i["decision"],
                            tuple(sorted(i["reasons"]))) for i in r["invoices"]),
        "payable_total": r["payable_total"], "held_total": r["held_total"],
        "bank": sorted(v.upper() for v in r["bank_change_vendors"]),
    }


def main():
    n = int(sys.argv[1])
    seed = int(sys.argv[2]) if len(sys.argv) > 2 else 1
    out = Path(__file__).resolve().parents[2] / "var" / "fuzz_fail"
    out.mkdir(parents=True, exist_ok=True)
    stats, diffs, kinds = Counter(), 0, Counter()
    for i in range(n):
        rng = random.Random(seed * 1_000_003 + i)
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            applied = make_pack(rng, folder, mutation_rate=0.85)
            ours, theirs = signature(run(folder)), signature(reference_run(str(folder)))
            stats[ours["pack_status"]] += 1
            for inv in ours.get("invoices", []):
                for reason in inv[3]:
                    stats[reason] += 1
            if ours != theirs:
                diffs += 1
                key = "status" if ours["pack_status"] != theirs["pack_status"] else ",".join(sorted(set(applied))) or "none"
                kinds[key] += 1
                if diffs <= 40:
                    dest = out / f"case_{seed}_{i}"
                    dest.mkdir(exist_ok=True)
                    for f in folder.glob("*.csv"):
                        (dest / f.name).write_text(f.read_text())
                    only_ours = [x for x in ours.get("invoices", []) if x not in theirs.get("invoices", [])]
                    only_theirs = [x for x in theirs.get("invoices", []) if x not in ours.get("invoices", [])]
                    (dest / "diff.json").write_text(json.dumps({"applied": applied, "ours_only": only_ours,
                                                                "reference_only": only_theirs, "ours": ours,
                                                                "reference": theirs}, indent=1, default=str))
    print(f"{n} packs, {diffs} differ")
    print("coverage:", dict(stats))
    print("differences by mutations applied:", kinds.most_common(15))


if __name__ == "__main__":
    main()
