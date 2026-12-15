"""Locust scenarios. Run through run_benchmarks.py, which sets the environment they read."""

import csv
import os
import random
import time

import gevent
import requests
from locust import User, constant, events, task

GATEWAY_URL = os.environ.get("GATEWAY_URL", "http://localhost:8000")
PROVIDER_URL = os.environ.get("PROVIDER_URL", "http://localhost:9000")
CHAT_PATH = "/v1/chat/completions"
MESSAGES = [{"role": "user", "content": "Benchmark ping"}]
PROMPTS = [f"Question number {i}" for i in range(20)]

# every finished request: (seconds since the test started, name, milliseconds, failed)
SAMPLES: list[tuple[float, str, float, bool]] = []
STARTED = {"at": time.time()}


def control(settings: dict) -> None:
    try:
        requests.post(f"{PROVIDER_URL}/control", json=settings, timeout=10)
    except requests.RequestException as exc:
        print(f"could not reach the benchmark provider: {exc}", flush=True)


def outage(start_s: float, end_s: float) -> None:
    gevent.sleep(start_s)
    control({"fail_models": {"primary-up": 503}})
    gevent.sleep(max(0.0, end_s - start_s))
    control({"fail_models": {}})


@events.test_start.add_listener
def on_test_start(environment, **kwargs):
    STARTED["at"] = time.time()
    SAMPLES.clear()
    window = os.environ.get("BENCH_OUTAGE")
    if window:
        start_s, end_s = (float(part) for part in window.split(","))
        gevent.spawn(outage, start_s, end_s)


@events.request.add_listener
def on_request(name, response_time, exception, **kwargs):
    elapsed = time.time() - STARTED["at"]
    SAMPLES.append((elapsed, name, float(response_time), exception is not None))


@events.test_stop.add_listener
def on_test_stop(environment, **kwargs):
    prefix = os.environ.get("BENCH_OUT")
    if not prefix:
        return
    with open(f"{prefix}_samples.csv", "w", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["t", "name", "ms", "failed"])
        for t, name, ms, failed in SAMPLES:
            writer.writerow([f"{t:.3f}", name, f"{ms:.2f}", int(failed)])


class BenchUser(User):
    abstract = True
    wait_time = constant(0)
    api_key = ""

    def on_start(self):
        self.session = requests.Session()
        if self.api_key:
            self.session.headers["Authorization"] = f"Bearer {self.api_key}"

    def call(self, name: str, url: str, payload: dict, stream: bool = False) -> None:
        started = time.perf_counter()
        first_chunk_ms = None
        length = 0
        error = None
        label = name
        try:
            with self.session.post(url, json=payload, stream=stream, timeout=120) as response:
                cache = response.headers.get("x-gateway-cache")
                if cache:
                    label = f"{name} {cache}"
                if response.status_code != 200:
                    length = len(response.content)
                    error = RuntimeError(f"HTTP {response.status_code}")
                elif stream:
                    finished = False
                    for line in response.iter_lines():
                        if not line:
                            continue
                        if first_chunk_ms is None:
                            first_chunk_ms = (time.perf_counter() - started) * 1000
                        length += len(line)
                        if line == b"data: [DONE]":
                            finished = True
                        elif line.startswith(b'data: {"error"'):
                            error = RuntimeError("error event inside the stream")
                    if not finished and error is None:
                        error = RuntimeError("the stream ended early")
                else:
                    length = len(response.content)
        except requests.RequestException as exc:
            error = exc
        elapsed = (time.perf_counter() - started) * 1000
        bus = self.environment.events
        bus.request.fire(
            request_type="POST",
            name=label,
            response_time=elapsed,
            response_length=length,
            exception=error,
            context={},
        )
        if first_chunk_ms is not None:
            bus.request.fire(
                request_type="POST",
                name=f"{label} first chunk",
                response_time=first_chunk_ms,
                response_length=0,
                exception=error,
                context={},
            )


def gateway_body(**extra) -> dict:
    return {"model": "bench/primary", "messages": MESSAGES} | extra


class Direct(BenchUser):
    @task
    def ping(self):
        body = {"model": "primary-up", "messages": MESSAGES}
        self.call("direct", f"{PROVIDER_URL}{CHAT_PATH}", body)


class DirectStream(BenchUser):
    @task
    def ping(self):
        body = {"model": "primary-up", "messages": MESSAGES, "stream": True}
        self.call("direct stream", f"{PROVIDER_URL}{CHAT_PATH}", body, stream=True)


class Baseline(BenchUser):
    api_key = os.environ.get("BENCH_KEY", "")

    @task
    def ping(self):
        self.call("gateway", f"{GATEWAY_URL}{CHAT_PATH}", gateway_body())


class Limits(BenchUser):
    api_key = os.environ.get("BENCH_KEY_LIMITS", "")

    @task
    def ping(self):
        self.call("gateway limits on", f"{GATEWAY_URL}{CHAT_PATH}", gateway_body())


class Streaming(BenchUser):
    api_key = os.environ.get("BENCH_KEY", "")

    @task
    def ping(self):
        self.call("gateway stream", f"{GATEWAY_URL}{CHAT_PATH}", gateway_body(stream=True), True)


class Cache(BenchUser):
    api_key = os.environ.get("BENCH_KEY_CACHE", "")

    @task
    def ask(self):
        question = random.choice(PROMPTS)
        body = {
            "model": "bench/primary",
            "temperature": 0,
            "messages": [{"role": "user", "content": question}],
        }
        self.call("cache", f"{GATEWAY_URL}{CHAT_PATH}", body)


class Resilient(BenchUser):
    api_key = os.environ.get("BENCH_KEY", "")
    wait_time = constant(0.2)

    @task
    def ask(self):
        self.call("with fallbacks", f"{GATEWAY_URL}{CHAT_PATH}", gateway_body())


class NoFallback(BenchUser):
    api_key = os.environ.get("BENCH_KEY_RESTRICTED", "")
    wait_time = constant(0.2)

    @task
    def ask(self):
        self.call("without fallbacks", f"{GATEWAY_URL}{CHAT_PATH}", gateway_body())
