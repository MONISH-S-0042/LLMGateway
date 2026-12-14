import asyncio
import copy
import json
import random
import time
import uuid
from collections import Counter

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

app = FastAPI(title="Fake LLM provider")

DEFAULTS: dict = {
    "latency_ms": 0,
    "stream_delay_ms": 5,
    "fail_rate": 0.0,
    "fail_status": 503,
    "fail_models": {},
    "tokens_out": 20,
    "reasoning_tokens": 0,
    "break_after_chunks": None,
}
state: dict = copy.deepcopy(DEFAULTS)
stats: Counter = Counter()


def error_response(status: int) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={
            "error": {
                "message": f"Simulated failure ({status})",
                "type": "fake_error",
                "code": str(status),
            }
        },
    )


def planned_failure(model: str) -> int | str | None:
    forced = state["fail_models"].get(model)
    if forced is not None:
        return forced
    if random.random() < state["fail_rate"]:
        return state["fail_status"]
    return None


def count_prompt_tokens(messages: list) -> int:
    chars = 0
    for message in messages:
        content = message.get("content")
        if isinstance(content, str):
            chars += len(content)
        elif isinstance(content, list):
            chars += sum(
                len(str(part.get("text", "")))
                for part in content
                if isinstance(part, dict)
            )
    return max(1, chars // 4)


def sse(payload: dict) -> bytes:
    return f"data: {json.dumps(payload)}\n\n".encode()


async def stream_chunks(
    model: str,
    completion_id: str,
    created: int,
    words: list[str],
    usage: dict,
    include_usage: bool,
):
    def chunk(delta: dict, finish_reason: str | None = None) -> dict:
        return {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
        }

    yield sse(chunk({"role": "assistant", "content": ""}))
    for index, word in enumerate(words):
        limit = state["break_after_chunks"]
        if limit is not None and index >= limit:
            raise RuntimeError("simulated connection drop")
        await asyncio.sleep(state["stream_delay_ms"] / 1000)
        yield sse(chunk({"content": word + " "}))
    yield sse(chunk({}, "stop"))
    if include_usage:
        yield sse(
            {
                "id": completion_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [],
                "usage": usage,
            }
        )
    yield b"data: [DONE]\n\n"


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    body = await request.json()
    model = body.get("model", "fake-model")
    stats["requests"] += 1
    stats[f"model:{model}"] += 1

    await asyncio.sleep(state["latency_ms"] / 1000)

    failure = planned_failure(model)
    if failure == "hang":
        await asyncio.sleep(3600)
    if isinstance(failure, int):
        stats["failures"] += 1
        return error_response(failure)

    prompt_tokens = count_prompt_tokens(body.get("messages", []))
    completion_tokens = int(state["tokens_out"])
    usage = {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens
        + completion_tokens
        + int(state["reasoning_tokens"]),
    }
    words = ["fake"] * max(1, completion_tokens)
    completion_id = "chatcmpl-" + uuid.uuid4().hex[:12]
    created = int(time.time())

    if not body.get("stream"):
        return {
            "id": completion_id,
            "object": "chat.completion",
            "created": created,
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": " ".join(words)},
                    "finish_reason": "stop",
                }
            ],
            "usage": usage,
        }

    include_usage = bool((body.get("stream_options") or {}).get("include_usage"))
    return StreamingResponse(
        stream_chunks(model, completion_id, created, words, usage, include_usage),
        media_type="text/event-stream",
    )


@app.get("/control")
async def get_control() -> dict:
    return {"state": state, "stats": dict(stats)}


@app.post("/control")
async def set_control(request: Request):
    changes = await request.json()
    unknown = sorted(set(changes) - set(DEFAULTS))
    if unknown:
        return JSONResponse(status_code=400, content={"unknown_settings": unknown})
    state.update(changes)
    return {"state": state}


@app.post("/control/reset")
async def reset_control() -> dict:
    state.clear()
    state.update(copy.deepcopy(DEFAULTS))
    stats.clear()
    return {"state": state}
