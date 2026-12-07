"""The model guard against a fake model provider that stalls, drops, fails or answers."""
import asyncio
import json

import httpx
import pytest

from prg import model_guard, service

DONE_STREAM = ['data: {"choices":[{"delta":{"content":"Hel"}}]}', "",
               'data: {"choices":[{"delta":{"content":"lo"},"finish_reason":"stop"}]}', "", "data: [DONE]", ""]


@pytest.fixture(autouse=True)
def isolated_var(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "VAR", tmp_path)


class Upstream:
    """Plays one behaviour per request, in order: 'ok', 'stall', 'ping_stall', 'unfinished', or an HTTP status."""

    def __init__(self, *plan):
        self.plan, self.seen = list(plan), []

    async def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.seen.append((body["model"], request.headers.get("authorization")))
        kind = self.plan.pop(0) if self.plan else "ok"
        if isinstance(kind, int):
            return httpx.Response(kind, json={"error": {"message": f"fake {kind}"}})
        if not body.get("stream"):
            return httpx.Response(200, json={"choices": [{"message": {"content": "hi"}, "finish_reason": "stop"}]})

        async def stream():
            if kind == "ok":
                for line in DONE_STREAM:
                    yield (line + "\n").encode()
            elif kind == "unfinished":
                yield (DONE_STREAM[0] + "\n\n").encode()
            elif kind == "stall":
                yield (DONE_STREAM[0] + "\n\n").encode()
                await asyncio.sleep(30)
            elif kind == "ping_stall":  # keep-alive comments only: must still count as a stall
                yield (DONE_STREAM[0] + "\n\n").encode()
                for _ in range(300):
                    await asyncio.sleep(0.05)
                    yield b": ping\n\n"
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=AsyncStream(stream()))


class AsyncStream(httpx.AsyncByteStream):
    def __init__(self, gen):
        self.gen = gen

    async def __aiter__(self):
        async for chunk in self.gen:
            yield chunk

    async def aclose(self):
        await self.gen.aclose()


def call(upstream: Upstream, stream=True, **cfg):
    settings = {"upstream": "http://fake/v1", "idle": 0.4, "total": 5, "retries": 2, "pause": 0, "fallback": "", **cfg}
    app = model_guard.create_app(settings)
    app.state.client = httpx.AsyncClient(transport=httpx.MockTransport(upstream.handler))

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://guard") as c:
            return await c.post("/v1/chat/completions", json={"model": "main-model", "stream": stream, "messages": []},
                                headers={"Authorization": "Bearer k"}, timeout=30)
    return asyncio.run(go())


def last_log() -> dict:
    return json.loads((service.VAR / "model_guard.jsonl").read_text().splitlines()[-1])


def test_a_good_reply_passes_through_whole():
    up = Upstream("ok")
    r = call(up)
    assert r.status_code == 200 and '"Hel"' in r.text and r.text.rstrip().endswith("data: [DONE]")
    assert up.seen == [("main-model", "Bearer k")]  # the key is passed on, untouched


@pytest.mark.parametrize("failure", ["stall", "ping_stall", "unfinished", 503, 429])
def test_a_failed_attempt_is_retried(failure):
    up = Upstream(failure, "ok")
    r = call(up)
    assert r.status_code == 200 and "data: [DONE]" in r.text
    assert len(up.seen) == 2 and len(last_log()["tries"]) == 2


def test_a_bad_request_is_not_retried():
    up = Upstream(401)
    r = call(up)
    assert r.status_code == 401 and len(up.seen) == 1


def test_fallback_model_after_retries():
    up = Upstream(503, 503, 503, "ok")
    r = call(up, fallback="backup-model")
    assert r.status_code == 200
    assert [m for m, _ in up.seen] == ["main-model"] * 3 + ["backup-model"]


def test_every_attempt_failing_gives_a_clear_error():
    up = Upstream(503, 503, 503)
    r = call(up)
    assert r.status_code == 503 and "every attempt failed" in r.json()["error"]["message"]


def test_non_streaming_reply():
    r = call(Upstream("ok"), stream=False)
    assert r.json()["choices"][0]["message"]["content"] == "hi"
