"""Model guard: a small OpenAI-compatible proxy between TrueForge and the model provider.

Why: a free model endpoint can stall mid-reply (we saw one hang for 21 minutes, sending only keep-alive
bytes, then drop the connection). TrueForge then waits and the turn fails. The guard reads each reply in
full before passing it on, so it can:

- cancel a reply that sends no real data for GUARD_IDLE_SECONDS (keep-alive lines do not count),
  or that takes longer than GUARD_TOTAL_SECONDS in all;
- retry a stalled, dropped, unfinished, 408, 429 or 5xx reply (GUARD_RETRIES times, with a pause);
- then, if MODEL_FALLBACK_ID is set, ask that model instead. MODEL_FALLBACK_BASE_URL and
  MODEL_FALLBACK_API_KEY send the fallback to a different provider (for example the TrueFoundry
  gateway); without them it goes to the same provider as the main model.

TrueForge only ever sees a complete reply or a clear error. Other 4xx errors (a bad key, a bad request)
are passed straight back. Each call is logged to var/model_guard.jsonl.

    uv run prg guard            # prg up starts it for you; MODEL_GUARD=off in .env turns it off
"""
from __future__ import annotations

import asyncio
import json
import os
import time
from datetime import datetime

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from . import service

RETRY_STATUS = {408, 409, 429, 500, 502, 503, 504, 520, 522, 524}
LOGGED_PARAMS = ("max_tokens", "reasoning_effort", "temperature", "parallel_tool_calls")
DROP_HEADERS = {"host", "content-length", "connection", "accept-encoding", "transfer-encoding"}


class Failed(Exception):
    """One attempt failed in a way worth retrying."""


def settings() -> dict:
    env = os.environ
    return {
        "upstream": env.get("MODEL_BASE_URL", "https://integrate.api.nvidia.com/v1").rstrip("/"),
        "idle": float(env.get("GUARD_IDLE_SECONDS", "60")),
        "total": float(env.get("GUARD_TOTAL_SECONDS", "420")),
        "retries": int(env.get("GUARD_RETRIES", "2")),
        "pause": float(env.get("GUARD_RETRY_PAUSE_SECONDS", "3")),
        "fallback": env.get("MODEL_FALLBACK_ID", "").strip(),
        "fallback_upstream": env.get("MODEL_FALLBACK_BASE_URL", "").strip().rstrip("/"),
        "fallback_key": env.get("MODEL_FALLBACK_API_KEY", "").strip(),
    }


async def _attempt(client: httpx.AsyncClient, url: str, headers: dict, body: dict, cfg: dict) -> Response:
    """One full request upstream. Returns the complete reply, or raises Failed (retry) / returns a 4xx."""
    started = time.monotonic()
    async with client.stream("POST", url, headers=headers, json=body,
                             timeout=httpx.Timeout(cfg["idle"], connect=20.0)) as upstream:
        if upstream.status_code in RETRY_STATUS:
            await upstream.aread()
            raise Failed(f"HTTP {upstream.status_code}")
        if upstream.status_code >= 400:  # a bad key or a bad request: retrying will not help
            content = await upstream.aread()
            return Response(content, status_code=upstream.status_code,
                            media_type=upstream.headers.get("content-type", "application/json"))
        if not body.get("stream"):
            content = await asyncio.wait_for(upstream.aread(), timeout=cfg["total"])
            json.loads(content)  # an unfinished body raises and is retried
            return Response(content, media_type="application/json")
        lines, done, finished, last_data = [], False, False, time.monotonic()
        iterator = upstream.aiter_lines().__aiter__()
        while True:
            now = time.monotonic()
            if now - started > cfg["total"]:
                raise Failed(f"took over {cfg['total']:.0f} s")
            wait = cfg["idle"] - (now - last_data)
            if wait <= 0:
                raise Failed(f"no data for {cfg['idle']:.0f} s")
            try:
                line = await asyncio.wait_for(iterator.__anext__(), timeout=wait)
            except StopAsyncIteration:
                break
            except asyncio.TimeoutError:
                raise Failed(f"no data for {cfg['idle']:.0f} s") from None
            lines.append(line)
            if line.startswith("data:"):
                payload = line[5:].strip()
                last_data = time.monotonic()  # keep-alive lines (": ...") do not count as data
                if payload == "[DONE]":
                    done = True
                    break
                if payload and '"finish_reason"' in payload:
                    try:
                        choices = json.loads(payload).get("choices") or []
                        finished = finished or any(c.get("finish_reason") for c in choices)
                    except json.JSONDecodeError:
                        raise Failed("broken data line") from None
        if not (done or finished):
            raise Failed("the reply ended before it was finished")
        text = "\n".join(lines) + ("\n" if done else "\n\ndata: [DONE]\n") + "\n"
        return Response(text, media_type="text/event-stream")


async def chat(request: Request) -> Response:
    cfg = request.app.state.cfg
    body = await request.json()
    path = request.url.path.removeprefix("/v1")
    url = cfg["upstream"] + path
    headers = {k: v for k, v in request.headers.items() if k.lower() not in DROP_HEADERS}
    plan = [body.get("model")] * (cfg["retries"] + 1)
    if cfg["fallback"] and cfg["fallback"] != body.get("model"):
        plan += [cfg["fallback"]] * 2
    tries, started = [], time.monotonic()
    response: Response | None = None
    main_tries = cfg["retries"] + 1
    for n, model in enumerate(plan):
        if n:
            await asyncio.sleep(cfg["pause"])
        t0 = time.monotonic()
        to, hdrs = url, headers
        if n >= main_tries and cfg.get("fallback_upstream"):
            to = cfg["fallback_upstream"] + path
            hdrs = {k: v for k, v in headers.items() if k.lower() not in ("authorization", "user-agent")}
            hdrs["user-agent"] = "payment-run-guard/1.0"  # the gateway's firewall refuses requests with no client name
            if cfg.get("fallback_key"):
                hdrs["authorization"] = "Bearer " + cfg["fallback_key"]
        try:
            response = await _attempt(request.app.state.client, to, hdrs, {**body, "model": model}, cfg)
            tries.append({"model": model, "outcome": f"ok {response.status_code}", "seconds": round(time.monotonic() - t0, 1)})
            break
        except (Failed, httpx.HTTPError, asyncio.TimeoutError, json.JSONDecodeError) as err:
            tries.append({"model": model, "outcome": f"{type(err).__name__}: {err}"[:200],
                          "seconds": round(time.monotonic() - t0, 1)})
    _log({"at": datetime.now().isoformat(timespec="seconds"), "path": path, "stream": bool(body.get("stream")),
          "seconds": round(time.monotonic() - started, 1), "tries": tries,
          "params": {k: body[k] for k in LOGGED_PARAMS if k in body}})
    if response is None:
        return JSONResponse({"error": {"message": f"model guard: every attempt failed ({tries[-1]['outcome']})",
                                       "type": "upstream_unavailable"}}, status_code=503)
    return response


async def passthrough(request: Request) -> Response:
    cfg = request.app.state.cfg
    headers = {k: v for k, v in request.headers.items() if k.lower() not in DROP_HEADERS}
    upstream = await request.app.state.client.request(
        request.method, cfg["upstream"] + request.url.path.removeprefix("/v1"), headers=headers,
        content=await request.body(), params=dict(request.query_params), timeout=60.0)
    return Response(upstream.content, status_code=upstream.status_code,
                    media_type=upstream.headers.get("content-type"))


def _log(entry: dict) -> None:
    path = service.VAR / "model_guard.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as f:
        f.write(json.dumps(entry) + "\n")


async def health(request: Request) -> Response:
    return JSONResponse({"ok": True, "upstream": request.app.state.cfg["upstream"]})


def create_app(cfg: dict | None = None) -> Starlette:
    app = Starlette(routes=[
        Route("/health", health),
        Route("/v1/chat/completions", chat, methods=["POST"]),
        Route("/v1/{rest:path}", passthrough, methods=["GET", "POST"]),
    ])
    app.state.cfg = cfg or settings()
    app.state.client = httpx.AsyncClient()
    return app


def serve(port: int) -> None:
    import uvicorn

    uvicorn.run(create_app(), host="127.0.0.1", port=port, log_level="warning")
