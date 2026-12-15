"""A small OpenAI-compatible provider for the benchmarks.

It answers after a configurable delay, can be told to fail, and counts what it receives.
Control: POST /control with JSON settings (or {"reset": true}). Counters: GET /stats.
"""

import asyncio
import copy
import json
import random
import time
from collections import Counter

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

app = FastAPI(title="Benchmark provider")

DEFAULTS = {
    "latency_ms": 100,  # time before the answer (or the first chunk) starts
    "stream_delay_ms": 10,  # pause between streamed chunks
    "tokens_out": 20,  # words in every answer
    "fail_rate": 0.0,  # share of calls that fail at random
    "fail_status": 503,  # status used by random failures
    "fail_models": {},  # upstream model -> status: that model always fails
}
state = copy.deepcopy(DEFAULTS)
stats: Counter = Counter()


def failure_status(upstream_model: str) -> int | None:
    forced = state["fail_models"].get(upstream_model)
    if forced:
        return int(forced)
    if state["fail_rate"] and random.random() < state["fail_rate"]:
        return int(state["fail_status"])
    return None


def prompt_tokens(payload: dict) -> int:
    text = "".join(str(m.get("content", "")) for m in payload.get("messages", []))
    return max(1, len(text) // 4)


def sse(data: dict) -> str:
    return f"data: {json.dumps(data, separators=(',', ':'))}\n\n"


async def stream_answer(upstream: str, prompt: int, words: int, delay: float, request_id: str):
    base = {
        "id": request_id,
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": upstream,
    }
    first = {"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}
    yield sse(base | {"choices": [first]})
    for _ in range(words):
        await asyncio.sleep(delay)
        piece = {"index": 0, "delta": {"content": "word "}, "finish_reason": None}
        yield sse(base | {"choices": [piece]})
    yield sse(base | {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
    usage = {"prompt_tokens": prompt, "completion_tokens": words, "total_tokens": prompt + words}
    yield sse(base | {"choices": [], "usage": usage})
    yield "data: [DONE]\n\n"


@app.post("/v1/chat/completions")
async def chat(request: Request):
    payload = await request.json()
    upstream = str(payload.get("model", ""))
    stats["requests"] += 1
    stats[f"model:{upstream}"] += 1
    await asyncio.sleep(state["latency_ms"] / 1000)

    status = failure_status(upstream)
    if status is not None:
        stats["failures"] += 1
        error = {"message": f"Simulated failure ({status})", "type": "simulated_error"}
        return JSONResponse({"error": error}, status_code=status)

    words = int(state["tokens_out"])
    prompt = prompt_tokens(payload)
    request_id = f"bench-{stats['requests']}"
    if payload.get("stream"):
        stats["streams"] += 1
        delay = state["stream_delay_ms"] / 1000
        return StreamingResponse(
            stream_answer(upstream, prompt, words, delay, request_id),
            media_type="text/event-stream",
        )
    return {
        "id": request_id,
        "object": "chat.completion",
        "created": int(time.time()),
        "model": upstream,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": " ".join(["word"] * words)},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": prompt,
            "completion_tokens": words,
            "total_tokens": prompt + words,
        },
    }


@app.post("/control")
async def control(request: Request):
    changes = await request.json()
    if changes.pop("reset", False):
        state.clear()
        state.update(copy.deepcopy(DEFAULTS))
        stats.clear()
    unknown = [name for name in changes if name not in DEFAULTS]
    if unknown:
        return JSONResponse({"error": f"unknown settings: {unknown}"}, status_code=400)
    state.update(changes)
    return state


@app.get("/stats")
async def get_stats():
    return dict(stats)


@app.get("/health")
async def health():
    return {"status": "ok"}
