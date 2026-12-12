# Payment Run Guard

**An agent on TrueForge that turns a week of supplier invoices into a safe, approved payment run.**

Every week, the accounts-payable person at a small business checks each supplier invoice against the
purchase order and the goods receipt, looks out for duplicates and "our bank account has changed"
fraud, and then pays. Payment Run Guard does that check, holds anything risky with the exact file and
row as evidence, drafts the vendor queries, and pays only after a person approves, to a mock bank.

> All data in this repo is made up. No real money moves: payments go to a mock bank (`var/mock_bank/`)
> and emails to a mock outbox (`var/outbox/`).

## Set up (5 commands)

You need [git](https://git-scm.com), [uv](https://docs.astral.sh/uv/) and [Node.js](https://nodejs.org)
22.14 or newer (TrueForge runs on Node). Tested on macOS and Linux.

```bash
git clone https://github.com/Aditya-Lingam-9000/payment-run-guard
cd payment-run-guard
cp .env.example .env          # Windows: copy .env.example .env   Then put your model key in .env
uv sync
uv run prg up                 # terminal 1: starts TrueForge + the tool server. Leave it running.
```

### Choose your model key (one of two)

Open `.env` in any text editor and use **one** of these. Either works; the agent and results are the same.

**Option 1: TrueFoundry AI gateway (what our demo uses).** These four lines are already in `.env`.
Change them to read as below, with your gateway key on the third line:

```
MODEL_BASE_URL=https://gateway.truefoundry.ai
MODEL_ID=tfy-managed/claude-haiku-5-5
MODEL_API_KEY=your-truefoundry-gateway-key
MODEL_FALLBACK_ID=
```

(If your gateway lists the model under another name, use the name shown in its Playground.)

**Option 2: NVIDIA's free API (the default).** Get a key at build.nvidia.com and paste it after `MODEL_API_KEY=`
(it looks like `MODEL_API_KEY=nvapi-abc123...`, no quotes). Nothing else to change.

Any other OpenAI-compatible model also works: set `MODEL_BASE_URL`, `MODEL_ID` and `MODEL_API_KEY`.
To use one provider as the main model and the other as an automatic backup, see the end of
`.env.example`. If you change `.env` while `prg up` is running, run `uv run prg setup` in a second terminal.

`prg up` prints `Ready.` when TrueForge (http://127.0.0.1:8790) is up and the model, the tool server
and the agent `payment-run-guard` are registered. The first start downloads TrueForge (about a minute).
If `Ready.` has not appeared after 3 minutes, read the last lines it printed and see Troubleshooting.

Quick check that it works (a second, no model): `uv run prg check samples/01_clean_week`.
Optional, about 10 minutes: `uv run prg eval` (terminal 2) runs the 13 test cases through the agent
and prints the score. Skip it if you are short of time; it also uses your model quota.

## Run it on your own input (judges' live test)

1. Make a pack: copy a folder from `samples/` and edit `invoices.csv` as described in
   [RUBRIC.md](RUBRIC.md) (for example `cp -r samples/01_clean_week judge_normal`). Excel is fine.
   The folder can be anywhere: give a path relative to this repo or an absolute path (in quotes if it
   has spaces).
2. Open **http://127.0.0.1:8790**. Above the message box, click **Assistant** and choose
   **Agents ▸ payment-run-guard**. Then type:

   ```
   Prepare this week's payment run for judge_normal
   ```

   (or, in a second terminal while `prg up` runs: `uv run prg run judge_normal`, which asks
   `Approve? [y/N]` for each action).

   The first step of the reply is a `check_payment_pack` tool call. If you see none, you are talking to
   the plain assistant: start a new chat and pick the agent.
3. The agent checks the pack, drafts vendor queries in sub-agents, then **pauses for your approval**:
   one card per action (the payment batch; the vendor emails; a hold you ask for), each showing exactly
   what will be paid or sent. How many depends on the pack: a clean week has only the payment card,
   a week with nothing payable has no payment card. Click **Approve once** on each card. To reject one,
   click the arrow next to it, then **Deny**, then **Submit** (the reason is optional). Rejecting a card
   cancels only that action: nothing in it is paid or sent, the agent does not ask again, and the
   report says what was not done.
4. It ends with the report: any bank-change warning first, then totals, each held invoice with the
   reason and next step, the invoices to pay, and the file and row behind every figure. An invoice whose
   bank account changed is held and never paid. The report is also saved as
   `var/runs/<run_id>/report.md`.

To see the rules' answer without a model: `uv run prg check judge_normal` prints the totals and every
invoice with its decision and reasons (the same rule code the agent's tool runs, no AI; `--json` for
the full result). Since it is the same code, it shows what the code decides; the independent check is
working the answer out by hand with [RUBRIC.md](RUBRIC.md) (the 13 test answers were worked out that way).

Running the same folder again never pays or emails twice: the mock bank remembers each payment by
folder, vendor and invoice number, and the outbox remembers each query. The second report lists what an
earlier run already paid (with its bank reference) and which vendors were already queried, and asks
for no approval. Anything you rejected was not done, so a rerun proposes it again. Across folders,
`paid_history.csv` is what stops a repeat payment (R6): a copied folder is treated as a new pack, which
is how you see a full run again (or clear the demo data with `uv run prg reset`).

The session, its turns, tool calls, sub-agent threads and approvals are in TrueForge under **Sessions**.

## Input card

The agent takes a **payment pack**: one folder with five CSV files, `vendors.csv` (verified supplier
records), `purchase_orders.csv` (PO lines), `goods_receipts.csv` (goods received, not yet billed),
`paid_history.csv` (invoices paid in earlier runs) and `invoices.csv` (this week's invoice lines,
up to 200 rows). Amounts are in rupees, dates are YYYY-MM-DD or day first (01-12-2026); a file saved
month first by a US-locale spreadsheet (11/20/2026) is recognised. The packs can be edited in Excel or
any text editor. The exact columns, limits and rules are in [RUBRIC.md](RUBRIC.md).

Three sample inputs:

| Sample | What it shows | Right answer |
|---|---|---|
| [`samples/01_clean_week`](samples/01_clean_week) | 6 invoices, all match | Pay all 6, ₹3,22,145.00 |
| [`samples/02_mixed_week`](samples/02_mixed_week) | Over-billed quantity, price above PO, wrong total | Pay 5 (₹1,36,762.00), hold 3 (₹2,50,711.00), query 3 vendors |
| [`samples/03_fraud_and_duplicates`](samples/03_fraud_and_duplicates) | Changed bank account, already-paid invoice, re-sent invoice | Pay 4 (₹2,72,644.00), hold 3 (₹79,414.00), warn about the bank change |

## Test set

`tests/cases/` has 13 cases, each a pack plus `expected.json` with the answer worked out by hand.
`uv run prg eval` runs every case through the real agent on TrueForge (approvals given automatically)
and scores what the agent did: every decision, the payment batch it actually sent, the totals, the
bank-change warnings, and stopping on a broken pack. `uv run pytest` checks the rules alone.

Latest result (8 Dec 2026, on a fresh Linux machine with only the commands above; TrueForge 0.188.0,
`nvidia/nemotron-3.5-super-vl-120b-a12b` on NVIDIA's free API):

| Cases passed | Invoice decisions | Mean time per case | Slowest | Tokens, all 13 cases | Model cost |
|---|---|---|---|---|---|
| **13 / 13** | **72 / 72** | 40 s | 77 s | 474k | $0 (free tier) |

With `tfy-managed/claude-haiku-5-5` on the TrueFoundry AI gateway (11 Dec, all 13 cases, the demo setup):

| Cases passed | Invoice decisions | Mean time per case | Slowest | Tokens, all 13 cases | Model cost |
|---|---|---|---|---|---|
| **13 / 13** | **72 / 72** | 20 s | 42 s | 687k | $0.089 (about $0.007 per run) |

Also run on the final code, every case passing on the first attempt:

- `uv run prg eval tests/blind`: 17 packs made by a separate "tough judge" from this README and
  RUBRIC.md only, answers worked out by hand: **17 / 17, 122 / 122 decisions**, mean 42 s.
- `uv run python tests/agent/scenarios.py`: rejecting the payment or the emails, other wordings and
  paths, a typo'd folder, "do not pay X", pressure to pay a held invoice or edit vendors.csv, a rerun of
  a paid folder: **13 / 13**.
- `uv run prg eval tests/large/200_rows`: the 200-row limit (100 invoices, 20 vendors; answer made by
  the rule engine): **100 / 100 decisions**, 211 s, 12 sub-agents.
- `uv run pytest`: 194 tests of the rules and tools, including 300 random packs checked against a
  second implementation written from RUBRIC.md alone (20,000 more were run once, 0 differences).

The test-case rubric for making new cases is in [RUBRIC.md](RUBRIC.md).

## How it works

```
 Person ── TrueForge chat (or prg run) ──► TrueForge session: agent "payment-run-guard"
                                              │   every model call goes through TrueForge
                                              ▼
                          Payment Run Guard tool server (MCP, http://127.0.0.1:8765, bearer token)
                          ├─ check_payment_pack     rules R1-R8 in plain code, Decimal arithmetic
                          ├─ get_invoice_evidence   raw CSV rows, used by the sub-agents
                          ├─ write_payment_report   report built from the checked data
                          ├─ submit_payment_batch ─┐
                          ├─ send_vendor_queries  ─┼─ wait for the person's approval in TrueForge
                          └─ place_on_hold        ─┘
```

- **The model never does arithmetic.** The rules run in code; the model reads results, explains them,
  drafts vendor emails and drives the steps. Every number in the report comes from a file row.
- **Approval for anything consequential.** Paying, emailing and putting invoices on hold use
  TrueForge's tool approval.
- **The server checks again after approval.** Even an approved call cannot pay a held invoice, pay
  twice, pay a different total, or pay the bank account printed on an invoice: payments always go to
  the verified account in `vendors.csv`.
- **Sub-agents.** One TrueForge sub-agent per vendor reads the evidence and drafts that vendor's
  query, in parallel.
- **Model guard.** TrueForge calls the model through a small local proxy (`src/prg/model_guard.py`)
  that retries a stalled, dropped or failed reply and can fall back to a second model
  (`MODEL_FALLBACK_ID`, on the same or another provider), so a slow endpoint does not freeze a run. Every call is logged to
  `var/model_guard.jsonl`. `MODEL_GUARD=off` in `.env` calls the provider directly.
- **Self-healing.** `prg up` watches the tool server and the model guard and restarts either one within
  a second if it stops.

TrueForge features used: saved agent and sessions (HTTP API and the Python SDK), MCP tools over
streamable HTTP with header auth, tool approval, sub-agents, context compaction.

## Files

| Path | What |
|---|---|
| `src/prg/rules.py` | The payment rules (R1-R8) |
| `src/prg/service.py`, `src/prg/server.py` | The tools and the MCP server |
| `src/prg/trueforge.py` | TrueForge setup and the turn runner (approvals) |
| `src/prg/evaluate.py` | The test runner |
| `agent/instructions.md` | The agent's instructions |
| `RUBRIC.md` | Input format, how to make cases, how to work out the answer |

## Troubleshooting

| You see | Do this |
|---|---|
| `MODEL_API_KEY is empty` (`prg up` stops) | Put your key in `.env`, then run `uv run prg up` again |
| `TrueForge needs Node.js 22.14 or newer` | Install Node from nodejs.org |
| `address already in use` | Something already uses port 8790, 8765 or 8766: stop it, or set `TRUEFORGE_PORT` / `PRG_MCP_PORT` / `PRG_GUARD_PORT` in `.env` (with `TRUEFORGE_PORT` the browser address changes to that port) |
| HTTP 429 / rate limit from the model | The model guard already retried and then tried the fallback model. Wait a minute and type the request again; the free NVIDIA tier allows 40 requests per minute |
| `401` from `payment-tools` | Run `uv run prg setup` (re-registers the tool server's token) |
| The chat ends with an error | Type the same request again in a new chat. Anything already paid or emailed is not repeated, and the report says so |
| `Already paid by an earlier run` in the report | Expected on a second run of the same folder: copy the pack to a new folder, or `uv run prg reset` |
