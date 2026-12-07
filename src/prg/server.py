"""MCP server for the Payment Run Guard agent (streamable HTTP on 127.0.0.1).

TrueForge calls these tools. The three action tools (submit_payment_batch, send_vendor_queries,
place_on_hold) are set to require a person's approval in the agent spec, and the server re-checks
every request against the stored rule result anyway.

    uv run prg serve            # http://127.0.0.1:8765/mcp, needs PRG_MCP_TOKEN
"""
from __future__ import annotations

import os
import secrets
from typing import Annotated

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from . import service

READ = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)
ACT = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=True)

mcp = MCPServer(
    name="payment-run-guard",
    instructions="Supplier-invoice checks and a mock bank. Numbers come from the tools; never compute them yourself.",
)


def _call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except service.ToolError as err:
        return {"error": str(err)}


@mcp.tool(annotations=READ)
def check_payment_pack(
    pack: Annotated[str, Field(description="Folder of the payment pack, e.g. samples/01_clean_week")],
) -> dict:
    """Check every invoice in a payment pack against the payment rules (R1-R8).

    Returns a run_id, the decision (PAY or HOLD) for each invoice with reasons and the file and row of
    every figure, the payable and held totals, and bank-change warnings. Call this first.
    """
    return _call(service.check_payment_pack, pack)


@mcp.tool(annotations=READ)
def get_invoice_evidence(
    run_id: str,
    invoice_ref: Annotated[str, Field(description="vendor_id:invoice_number, as in check_payment_pack")],
) -> dict:
    """The raw CSV rows behind one invoice: its lines, the PO lines, receipts, paid records and vendor record."""
    return _call(service.get_invoice_evidence, run_id, invoice_ref)


@mcp.tool(annotations=READ)
def write_payment_report(
    run_id: str,
    summary: Annotated[str, Field(description="Two or three plain sentences for the person: what to pay, what is held and why")] = "",
    notes: Annotated[dict[str, str] | None, Field(description="Optional next step per held invoice, keyed by invoice_ref")] = None,
) -> dict:
    """Write the payment run report. All numbers and sources come from the checked data; you add only words."""
    return _call(service.write_payment_report, run_id, notes, summary)


@mcp.tool(annotations=ACT)
def submit_payment_batch(
    run_id: str,
    invoices: Annotated[list[str], Field(description="invoice_refs of PAY invoices only, or [\"ALL_PAY\"] for every PAY invoice of the run")],
    expected_total: Annotated[str, Field(description="The payable total from check_payment_pack, e.g. 136762.00")],
) -> dict:
    """Pay the listed PAY invoices through the mock bank (needs the person's approval).

    One transfer per vendor, always to the verified account in vendors.csv. HOLD invoices, duplicates
    and a wrong total are refused.
    """
    return _call(service.submit_payment_batch, run_id, invoices, expected_total)


class VendorQuery(BaseModel):
    vendor_id: str
    invoices: list[str] = Field(description="invoice_refs of this vendor's HOLD invoices")
    subject: str
    body: str = Field(description="Polite, specific: which invoice, which figure is wrong, what you need from them")


@mcp.tool(annotations=ACT)
def send_vendor_queries(run_id: str, queries: list[VendorQuery]) -> dict:
    """Email vendors about their held invoices through the mock outbox (needs the person's approval).

    Never use this to confirm a bank-detail change: that must be verified by phone with a known contact.
    """
    return _call(service.send_vendor_queries, run_id, [q.model_dump() for q in queries])


@mcp.tool(annotations=ACT)
def place_on_hold(
    run_id: str,
    invoice_ref: str,
    reason: Annotated[str, Field(description="Why this PAY invoice should not be paid this week")],
) -> dict:
    """Hold an invoice the rules would pay (needs the person's approval). Holds can only make a run stricter."""
    return _call(service.place_on_hold, run_id, invoice_ref, reason)


class _BearerAuth:
    """Reject any request without 'Authorization: Bearer <PRG_MCP_TOKEN>'."""

    def __init__(self, app, token: str):
        self.app, self.expected = app, f"Bearer {token}".encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            auth = dict(scope.get("headers") or []).get(b"authorization", b"")
            if not secrets.compare_digest(auth, self.expected):
                await send({"type": "http.response.start", "status": 401,
                            "headers": [(b"content-type", b"text/plain")]})
                await send({"type": "http.response.body", "body": b"missing or wrong bearer token"})
                return
        await self.app(scope, receive, send)


def serve(host: str = "127.0.0.1", port: int = 8765) -> None:
    import uvicorn

    token = os.environ.get("PRG_MCP_TOKEN", "")
    if len(token) < 16:
        raise SystemExit("Set PRG_MCP_TOKEN (16+ characters) in .env; `uv run prg setup` creates one.")
    app = _BearerAuth(mcp.streamable_http_app(host=host), token)
    print(f"Payment Run Guard MCP server on http://{host}:{port}/mcp")
    uvicorn.run(app, host=host, port=port, log_level="warning")
