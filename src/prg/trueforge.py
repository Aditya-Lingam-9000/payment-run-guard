"""Everything that talks to TrueForge: setup (model, MCP server, saved agent) and running a turn.

Uses the official trueforge-sdk and the 0.185+ turn lifecycle: a turn that needs approval pauses
(turn.update status=paused); we subscribe from the last event id, send user.tool_approval events to
the same turn, and keep reading until turn.done.
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from trueforge_sdk import TrueForge
from trueforge_sdk.events import is_event_delta, merge_event_delta

from .service import HOME

AGENT_NAME = "payment-run-guard"
MCP_NAME = "payment-tools"
PROVIDER_NAME = "llm"
MODEL_NAME = "main"
APPROVAL_TOOLS = ["submit_payment_batch", "send_vendor_queries", "place_on_hold"]
INSTRUCTION = "Prepare this week's payment run for {pack}"


def base_url() -> str:
    return os.environ.get("TRUEFORGE_URL", f"http://127.0.0.1:{os.environ.get('TRUEFORGE_PORT', '8790')}").rstrip("/")


def client(timeout: int = 900) -> TrueForge:
    return TrueForge(base_url=base_url(), timeout=timeout)


def agent_spec() -> dict:
    return {
        "model": {
            "type": "fixed",
            "name": f"{PROVIDER_NAME}/{MODEL_NAME}",
            "params": {"temperature": float(os.environ.get("MODEL_TEMPERATURE", "0.1")),
                       "max_tokens": int(os.environ.get("MODEL_MAX_OUTPUT", "8192"))},
        },
        "instructions": (HOME / "agent" / "instructions.md").read_text(),
        "mcp_servers": [{
            "name": MCP_NAME,
            "enable_tools": ["@all"],
            "preload": True,  # approval cards then show the real tool name and arguments
            "require_approval_for_tools": APPROVAL_TOOLS,
        }],
        "config": {
            "iteration_limit": 60,
            "dynamic_sub_agents": {"enabled": True},
            "ask_user_questions": {"enabled": False},  # a live run must finish without questions
            "generative_ui": {"enabled": False},
            "web_search": {"enabled": False},
            "context_management": {"compaction": {"enabled": True}},
        },
    }


def model_url() -> str:
    """Where TrueForge sends model calls: the model guard (default), or the provider itself with MODEL_GUARD=off."""
    if os.environ.get("MODEL_GUARD", "on").lower() == "off":
        return os.environ.get("MODEL_BASE_URL", "https://integrate.api.nvidia.com/v1")
    return f"http://127.0.0.1:{os.environ.get('PRG_GUARD_PORT', '8766')}/v1"


def setup(mcp_url: str, token: str) -> list[str]:
    """Register the model provider, the MCP server and the saved agent. Safe to run again."""
    tf = client(timeout=60)
    done = []
    key = os.environ.get("MODEL_API_KEY", "")
    if not key:
        raise SystemExit("MODEL_API_KEY is empty: put your model key in .env (see .env.example).")
    tf.settings.model_providers.create_or_update(manifest={
        "type": "custom",
        "name": PROVIDER_NAME,
        "base_url": model_url(),
        "auth": {"api_key": key},
        "models": [{
            "name": MODEL_NAME,
            "model_id": os.environ.get("MODEL_ID", "nvidia/nemotron-3.5-super-vl-120b-a12b"),
            "properties": {"context_length": int(os.environ.get("MODEL_CONTEXT", "131072")),
                           "max_output_tokens": int(os.environ.get("MODEL_MAX_OUTPUT", "8192")),
                           "reasoning_efforts": ["medium"]},
        }],
    })
    done.append(f"model provider '{PROVIDER_NAME}' -> {os.environ.get('MODEL_ID', 'nvidia/nemotron-3.5-super-vl-120b-a12b')}"
                f" via {model_url()}")
    tf.settings.mcp_servers.create_or_update(manifest={
        "type": "remote",
        "name": MCP_NAME,
        "url": mcp_url,
        "description": "Payment Run Guard tools: invoice checks, report, mock bank and mock outbox",
        "auth": {"type": "header", "headers": {"Authorization": f"Bearer {token}"}},
    })
    done.append(f"MCP server '{MCP_NAME}' -> {mcp_url}")
    spec = agent_spec()
    existing = next((a for a in _items(tf.agents.list()) if _get(a, "name") == AGENT_NAME), None)
    description = "Turns a week of supplier invoices into a safe, approved payment run."
    if existing:
        tf.agents.update(agent_id=_get(existing, "id"), manifest=spec, description=description)
    else:
        tf.agents.create(name=AGENT_NAME, description=description, manifest=spec)
    done.append(f"agent '{AGENT_NAME}' saved (approval needed for {', '.join(APPROVAL_TOOLS)})")
    return done


def _items(response) -> list:
    data = getattr(response, "data", response)
    return list(getattr(data, "items", None) or data or [])


def _get(obj, name: str):
    return obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)


# ---------------------------------------------------------------- running a turn

@dataclass
class TurnResult:
    session_id: str
    turn_id: str | None = None
    status: str = "unknown"
    final_text: str = ""
    tool_calls: list[dict] = field(default_factory=list)
    approvals: list[dict] = field(default_factory=list)
    sub_agents: int = 0
    metrics: dict = field(default_factory=dict)
    seconds: float = 0.0
    error: str = ""

    @property
    def url(self) -> str:
        return f"{base_url()}/sessions/{self.session_id}"


Decide = Callable[[str, dict], tuple[bool, str]]


def _text(content) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    return "".join(getattr(p, "text", "") or (p.get("text", "") if isinstance(p, dict) else "") for p in content)


def run_turn(message: str, decide: Decide, on_event: Callable[[str], None] = lambda s: None,
             session_id: str | None = None) -> TurnResult:
    """Send one message to the saved agent and drive the turn to the end, answering approvals with decide()."""
    tf = client()
    if session_id is None:
        session_id = tf.sessions.create(agent={"name": AGENT_NAME}).data.id
    result = TurnResult(session_id=session_id)
    events: dict[str, object] = {}
    state = {"last": None, "pending": [], "paused": False}
    started = time.monotonic()

    def consume(stream) -> None:
        state["paused"] = False
        for event in stream:
            state["last"] = event.id
            if is_event_delta(event):
                base = events.get(event.id)
                if base is not None:
                    merge_event_delta(base, event)
                continue
            events[event.id] = event
            kind = event.type
            if kind == "turn.created":
                result.turn_id = event.turn_id
            elif kind == "thread.created" and getattr(event, "parent", None):
                result.sub_agents += 1
                on_event("sub-agent started")
            elif kind == "tool.response":
                on_event("tool result received")
            elif kind == "tool.approval_required":
                state["pending"].append(event)
            elif kind == "turn.update" and event.state.status == "paused":
                state["paused"] = True
                return
            elif kind == "turn.done":
                result.status = event.state.status
                metrics = getattr(event.state, "metrics", None)
                if metrics is not None:
                    result.metrics = metrics.dict() if hasattr(metrics, "dict") else dict(metrics)
                output = getattr(event.state, "output", None)
                if output is not None:
                    result.final_text = _text(getattr(output, "content", None))
                if result.status == "error":
                    result.error = getattr(event.state, "message", "") or "turn failed"
                return

    with tf.sessions.create_turn_stream(session_id=session_id,
                                        input=[{"type": "user.message", "content": message}]) as stream:
        consume(stream)
    while state["paused"]:
        answers = []
        for pending in state["pending"]:
            for ref in pending.tool_calls:
                msg = events.get(ref.source_event_id)
                call = next((c for c in (getattr(msg, "tool_calls", None) or []) if c.id == ref.id), None)
                if call is None:
                    continue
                name = getattr(getattr(call, "tool_info", None), "name", None) or call.function.name
                try:
                    args = json.loads(call.function.arguments or "{}")
                except json.JSONDecodeError:
                    args = {"raw": call.function.arguments}
                allow, reason = decide(name, args)
                result.approvals.append({"tool": name, "allowed": allow, "arguments": args})
                on_event(f"approval {'given' if allow else 'refused'}: {name}")
                answers.append({"type": "user.tool_approval", "thread_id": pending.thread_id, "tool_call_id": ref.id,
                                "approval": {"status": "allow"} if allow else {"status": "deny", "reason": reason}})
        state["pending"] = []
        if not answers:
            result.error = "turn paused without an approval we can answer"
            break
        with tf.sessions.subscribe_to_turn(session_id=session_id, turn_id=result.turn_id,
                                           after_event_id=state["last"], request_options={"timeout": 900}) as resume:
            tf.sessions.create_turn_events(session_id=session_id, turn_id=result.turn_id, events=answers)
            consume(resume)
    result.seconds = round(time.monotonic() - started, 1)
    # Tool calls arrive in pieces (deltas); count them once the messages are complete.
    for event in events.values():
        if getattr(event, "type", "") == "model.message":
            for call in getattr(event, "tool_calls", None) or []:
                name = getattr(getattr(call, "tool_info", None), "name", None) or call.function.name
                result.tool_calls.append({"name": name, "thread_id": getattr(event, "thread_id", None),
                                          "arguments": call.function.arguments})
    return result


def write_transcript(result: TurnResult, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({k: v for k, v in result.__dict__.items()}, indent=2, default=str))
