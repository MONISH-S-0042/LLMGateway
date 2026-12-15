"""Runs the benchmark scenarios against a gateway that is already running.

Setup is described in benchmarks/README.md. Usage:
    python benchmarks/run_benchmarks.py --quick     a short smoke run
    python benchmarks/run_benchmarks.py             every scenario
    python benchmarks/run_benchmarks.py cache       one scenario
"""

import argparse
import csv
import json
import os
import platform
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import requests

HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results"
GATEWAY_URL = os.environ.get("GATEWAY_URL", "http://localhost:8000")
PROVIDER_URL = os.environ.get("PROVIDER_URL", "http://localhost:9000")
ADMIN_KEY = os.environ.get("ADMIN_API_KEY", "")

SCENARIOS = {
    "direct": {
        "classes": ["Direct"],
        "users": 10,
        "seconds": 40,
        "warmup": 8,
        "provider": {"latency_ms": 100},
    },
    "overhead": {
        "classes": ["Baseline"],
        "users": 10,
        "seconds": 40,
        "warmup": 8,
        "provider": {"latency_ms": 100},
        "key": "plain",
    },
    "limits": {
        "classes": ["Limits"],
        "users": 10,
        "seconds": 40,
        "warmup": 8,
        "provider": {"latency_ms": 100},
        "key": "limits",
    },
    "saturation": {
        "classes": ["Baseline"],
        "users": 100,
        "seconds": 40,
        "warmup": 8,
        "provider": {"latency_ms": 100},
        "key": "plain",
    },
    "direct_stream": {
        "classes": ["DirectStream"],
        "users": 10,
        "seconds": 40,
        "warmup": 8,
        "provider": {"latency_ms": 100, "stream_delay_ms": 10},
    },
    "streaming": {
        "classes": ["Streaming"],
        "users": 10,
        "seconds": 40,
        "warmup": 8,
        "provider": {"latency_ms": 100, "stream_delay_ms": 10},
        "key": "plain",
    },
    "cache": {
        "classes": ["Cache"],
        "users": 10,
        "seconds": 40,
        "warmup": 0,
        "provider": {"latency_ms": 100},
        "key": "cache",
    },
    "failures": {
        "classes": ["Resilient", "NoFallback"],
        "users": 20,
        "seconds": 120,
        "warmup": 0,
        "provider": {"latency_ms": 100},
        "outage": True,
    },
}


def admin(method: str, path: str, **kwargs):
    response = requests.request(
        method,
        f"{GATEWAY_URL}{path}",
        headers={"Authorization": f"Bearer {ADMIN_KEY}"},
        timeout=30,
        **kwargs,
    )
    response.raise_for_status()
    return response.json()


def provider(**settings) -> dict:
    response = requests.post(f"{PROVIDER_URL}/control", json=settings, timeout=10)
    response.raise_for_status()
    return response.json()


def provider_stats() -> dict:
    return requests.get(f"{PROVIDER_URL}/stats", timeout=10).json()


def metrics_text() -> str:
    reply = requests.get(
        f"{GATEWAY_URL}/metrics", headers={"Authorization": f"Bearer {ADMIN_KEY}"}, timeout=30
    )
    reply.raise_for_status()
    return reply.text


def metric_sum(text: str, name: str, **labels: str) -> float:
    total = 0.0
    for line in text.splitlines():
        if line.startswith("#") or not line.startswith(name + "{"):
            continue
        head, _, value = line.rpartition(" ")
        if all(f'{key}="{wanted}"' in head for key, wanted in labels.items()):
            total += float(value)
    return total


def create_keys() -> dict:
    # a new team every run, so cache entries from an earlier run can never answer this one
    stamp = datetime.now(UTC).strftime("%m%d-%H%M%S")
    team = admin("POST", "/admin/teams", json={"name": f"bench-{stamp}"})
    specs = {
        "plain": {},
        "limits": {
            "rpm_limit": 1_000_000,
            "token_limit": 1_000_000_000,
            "monthly_budget_usd": 1000,
        },
        "cache": {"cache_enabled": True},
        "restricted": {"allowed_models": ["bench/primary"]},
    }
    keys = {}
    for label, fields in specs.items():
        body = {"team_id": team["id"], "name": f"bench-{label}-{stamp}", **fields}
        created = admin("POST", "/admin/keys", json=body)
        keys[label] = {"id": created["id"], "key": created["key"]}
    return keys


def preflight(keys: dict) -> None:
    for url, label in ((f"{GATEWAY_URL}/ready", "gateway"), (f"{PROVIDER_URL}/health", "provider")):
        try:
            requests.get(url, timeout=5).raise_for_status()
        except requests.RequestException as exc:
            sys.exit(f"The {label} is not reachable at {url}: {exc}")
    provider(reset=True)
    reply = requests.post(
        f"{GATEWAY_URL}/v1/chat/completions",
        headers={"Authorization": f"Bearer {keys['plain']['key']}"},
        json={"model": "bench/primary", "messages": [{"role": "user", "content": "preflight"}]},
        timeout=30,
    )
    if reply.status_code != 200 or provider_stats().get("requests") != 1:
        sys.exit(
            "The gateway is not running in benchmark mode (its request did not reach the "
            "benchmark provider). Nothing was run. See benchmarks/README.md, step 3."
        )


def percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    return values[min(len(values) - 1, int(len(values) * p / 100))]


def stats_for(items: list[tuple[float, bool]], window: float) -> dict:
    ok = sorted(ms for ms, failed in items if not failed)
    row = {
        "requests": len(items),
        "failures": sum(1 for _, failed in items if failed),
        "per_second": round(len(items) / window, 1),
    }
    if ok:
        row.update(
            mean_ms=round(sum(ok) / len(ok), 1),
            p50_ms=round(percentile(ok, 50), 1),
            p95_ms=round(percentile(ok, 95), 1),
            p99_ms=round(percentile(ok, 99), 1),
            max_ms=round(ok[-1], 1),
        )
    return row


def read_samples(path: Path) -> list[tuple[float, str, float, bool]]:
    with open(path, newline="") as handle:
        return [
            (float(r["t"]), r["name"], float(r["ms"]), r["failed"] == "1")
            for r in csv.DictReader(handle)
        ]


def summarize(samples: list, warmup: float) -> dict:
    end = max((sample[0] for sample in samples), default=0.0)
    window = max(1.0, end - warmup)
    grouped: dict[str, list[tuple[float, bool]]] = {}
    for t, name, ms, failed in samples:
        if t >= warmup:
            grouped.setdefault(name, []).append((ms, failed))
    return {name: stats_for(items, window) for name, items in sorted(grouped.items())}


def timeline(samples: list, bucket: int = 10) -> list[dict]:
    names = sorted({s[1] for s in samples if not s[1].endswith("first chunk")})
    end = max((s[0] for s in samples), default=0.0)
    rows = []
    for lo in range(0, int(end) + 1, bucket):
        row: dict = {"from_s": lo, "to_s": lo + bucket}
        for name in names:
            items = [
                (ms, failed) for t, n, ms, failed in samples if n == name and lo <= t < lo + bucket
            ]
            ok = sorted(ms for ms, failed in items if not failed)
            row[name] = {
                "requests": len(items),
                "success_pct": round(100 * len(ok) / len(items), 1) if items else None,
                "p50_ms": round(percentile(ok, 50)) if ok else None,
            }
        rows.append(row)
    return rows


def usage_totals(key_id: int, since: datetime) -> dict:
    params = {"key_id": key_id, "since": since.isoformat()}
    return admin("GET", "/admin/usage", params=params)["totals"]


def settled_usage(key_id: int, since: datetime, timeout: int = 90) -> dict:
    # the usage rows are written in the background: wait until the count stops changing
    last, steady = -1, 0
    deadline = time.time() + timeout
    totals = usage_totals(key_id, since)
    while time.time() < deadline:
        totals = usage_totals(key_id, since)
        steady = steady + 1 if totals["requests"] == last else 0
        last = totals["requests"]
        if steady >= 3:
            break
        time.sleep(1)
    return totals


def run_locust(name: str, spec: dict, keys: dict, seconds: int) -> None:
    env = os.environ.copy()
    env.update(
        {
            "GATEWAY_URL": GATEWAY_URL,
            "PROVIDER_URL": PROVIDER_URL,
            "BENCH_KEY": keys["plain"]["key"],
            "BENCH_KEY_LIMITS": keys["limits"]["key"],
            "BENCH_KEY_CACHE": keys["cache"]["key"],
            "BENCH_KEY_RESTRICTED": keys["restricted"]["key"],
            "BENCH_OUT": str(RESULTS / name),
        }
    )
    if spec.get("outage"):
        env["BENCH_OUTAGE"] = f"{seconds * 0.25:.1f},{seconds * 0.75:.1f}"
    command = [
        sys.executable,
        "-m",
        "locust",
        "-f",
        str(HERE / "locustfile.py"),
        "--headless",
        "--users",
        str(spec["users"]),
        "--spawn-rate",
        str(spec["users"]),
        "--run-time",
        f"{seconds}s",
        "--csv",
        str(RESULTS / name),
        "--only-summary",
        "--exit-code-on-error",
        "0",
        *spec["classes"],
    ]
    subprocess.run(command, env=env, check=True, timeout=seconds + 180)


def run_scenario(name: str, spec: dict, keys: dict, quick: bool) -> dict:
    seconds = spec["seconds"]
    warmup = spec["warmup"]
    if quick:
        seconds = 40 if spec.get("outage") else 12
        warmup = min(warmup, 3)
    print(f"\n=== {name}: {spec['users']} users for {seconds} s ===", flush=True)
    provider(reset=True, **spec["provider"])
    before = metrics_text()
    started = datetime.now(UTC)
    run_locust(name, spec, keys, seconds)

    samples = read_samples(RESULTS / f"{name}_samples.csv")
    result: dict = {
        "users": spec["users"],
        "seconds": seconds,
        "warmup_s": warmup,
        "stats": summarize(samples, warmup),
        "provider_calls": provider_stats().get("requests", 0),
        "sent": sum(1 for s in samples if not s[1].endswith("first chunk")),
    }
    if spec.get("key"):
        totals = settled_usage(keys[spec["key"]]["id"], started)
        result["usage"] = {
            field: totals[field]
            for field in (
                "requests",
                "cache_hits",
                "cache_misses",
                "cost_micro_usd",
                "saved_micro_usd",
            )
        }
    if spec.get("outage"):
        result["outage_s"] = [seconds * 0.25, seconds * 0.75]
        result["timeline"] = timeline(samples)
        after = metrics_text()
        result["gateway_counters"] = {
            "fallbacks": metric_sum(after, "gateway_fallbacks_total", from_model="bench/primary")
            - metric_sum(before, "gateway_fallbacks_total", from_model="bench/primary"),
            "circuit_opened": metric_sum(
                after, "gateway_circuit_opened_total", model="bench/primary"
            )
            - metric_sum(before, "gateway_circuit_opened_total", model="bench/primary"),
            "provider_failures": metric_sum(
                after, "gateway_provider_failures_total", model="bench/primary"
            )
            - metric_sum(before, "gateway_provider_failures_total", model="bench/primary"),
        }
    provider(reset=True)
    return result


def settle_breaker(keys: dict) -> None:
    # leave the circuit closed for whatever runs next
    print("Waiting for the circuit breaker's cool-down...", flush=True)
    time.sleep(35)
    requests.post(
        f"{GATEWAY_URL}/v1/chat/completions",
        headers={"Authorization": f"Bearer {keys['plain']['key']}"},
        json={"model": "bench/primary", "messages": [{"role": "user", "content": "settle"}]},
        timeout=30,
    )


# ---------- the report ----------


def fmt(value, digits: int = 0) -> str:
    return "-" if value is None else f"{value:,.{digits}f}"


def md_table(headers: list[str], rows: list[list[str]]) -> list[str]:
    lines = ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers)]
    lines += ["| " + " | ".join(row) + " |" for row in rows]
    return [*lines, ""]


def stat(results: dict, scenario: str, name: str, field: str):
    return results.get(scenario, {}).get("stats", {}).get(name, {}).get(field)


def phase(lo: int, hi: int, outage: list[float]) -> str:
    start, end = outage
    if hi <= start:
        return "healthy"
    if lo >= end:
        return "primary restored"
    if lo >= start and hi <= end:
        return "primary down"
    return "switching"


def render(summary: dict) -> str:
    s = summary["scenarios"]
    out = ["# Benchmark results", "", f"_{summary['environment']}_", ""]
    out += [
        "These numbers measure the gateway itself, against a fake provider that answers after a",
        "fixed delay. They are not the speed of Groq or Gemini, and the load generator shares",
        "the machine with the gateway, so treat them as a floor, not a production figure.",
        "",
    ]

    if "direct" in s or "overhead" in s:
        out += ["## Overhead of the gateway (10 concurrent users, provider delay 100 ms)", ""]
        rows = []
        for label, scenario, name in (
            ("Direct to the provider", "direct", "direct"),
            ("Through the gateway", "overhead", "gateway"),
            ("Gateway with limits and budget on", "limits", "gateway limits on"),
        ):
            rows.append(
                [
                    label,
                    fmt(stat(s, scenario, name, "per_second"), 1),
                    fmt(stat(s, scenario, name, "p50_ms"), 1),
                    fmt(stat(s, scenario, name, "p95_ms"), 1),
                    fmt(stat(s, scenario, name, "p99_ms"), 1),
                    fmt(stat(s, scenario, name, "failures")),
                ]
            )
        out += md_table(["Setup", "req/s", "p50 ms", "p95 ms", "p99 ms", "failures"], rows)
        base50 = stat(s, "direct", "direct", "p50_ms")
        gate50 = stat(s, "overhead", "gateway", "p50_ms")
        gate95 = stat(s, "overhead", "gateway", "p95_ms")
        base95 = stat(s, "direct", "direct", "p95_ms")
        lim50 = stat(s, "limits", "gateway limits on", "p50_ms")
        if None not in (base50, gate50):
            out.append(f"- Gateway overhead at p50: **{gate50 - base50:.1f} ms**")
        if None not in (base95, gate95):
            out.append(f"- Gateway overhead at p95: **{gate95 - base95:.1f} ms**")
        if None not in (gate50, lim50):
            out.append(
                f"- Added by limits, quota and budget checks (p50): **{lim50 - gate50:.1f} ms**"
            )
        out.append("")

    if "saturation" in s:
        r = s["saturation"]
        g = r["stats"].get("gateway", {})
        out += [f"## Throughput of one worker ({r['users']} concurrent users)", ""]
        out += md_table(
            ["req/s", "p50 ms", "p95 ms", "p99 ms", "failures", "sent", "usage rows written"],
            [
                [
                    fmt(g.get("per_second"), 1),
                    fmt(g.get("p50_ms"), 1),
                    fmt(g.get("p95_ms"), 1),
                    fmt(g.get("p99_ms"), 1),
                    fmt(g.get("failures")),
                    fmt(r["sent"]),
                    fmt(r.get("usage", {}).get("requests")),
                ]
            ],
        )

    if "streaming" in s or "direct_stream" in s:
        out += ["## Streaming (provider: 100 ms to the first chunk, 10 ms between chunks)", ""]
        rows = []
        for label, scenario, name in (
            ("Direct to the provider", "direct_stream", "direct stream"),
            ("Through the gateway", "streaming", "gateway stream"),
        ):
            rows.append(
                [
                    label,
                    fmt(stat(s, scenario, f"{name} first chunk", "p50_ms"), 1),
                    fmt(stat(s, scenario, f"{name} first chunk", "p95_ms"), 1),
                    fmt(stat(s, scenario, name, "p50_ms"), 1),
                    fmt(stat(s, scenario, name, "p95_ms"), 1),
                ]
            )
        out += md_table(
            ["Setup", "first chunk p50 ms", "first chunk p95 ms", "whole answer p50 ms", "p95 ms"],
            rows,
        )

    if "cache" in s:
        r = s["cache"]
        usage = r.get("usage", {})
        rows_written = usage.get("requests") or 0
        hits = usage.get("cache_hits", 0)
        sent = r["sent"] or 1
        spent = usage.get("cost_micro_usd", 0)
        saved = usage.get("saved_micro_usd", 0)
        out += ["## Exact cache (20 distinct deterministic prompts, 10 users)", ""]
        out += [
            f"- Requests sent: **{sent:,}**, provider calls: **{r['provider_calls']:,}**"
            f" ({100 * (1 - r['provider_calls'] / sent):.1f}% avoided)",
            f"- Hit ratio (hits and coalesced): **{100 * hits / rows_written:.1f}%**"
            if rows_written
            else "- Hit ratio: not available",
            f"- Spent {spent:,} micro-USD, saved {saved:,} micro-USD"
            + (
                f" ({100 * saved / (spent + saved):.1f}% of what it would have cost)"
                if spent + saved
                else ""
            ),
            "",
        ]
        rows = []
        for name in ("cache miss", "cache coalesced", "cache hit"):
            row = r["stats"].get(name)
            if row:
                rows.append(
                    [
                        name,
                        fmt(row["requests"]),
                        fmt(row.get("p50_ms"), 1),
                        fmt(row.get("p95_ms"), 1),
                        fmt(row.get("p99_ms"), 1),
                    ]
                )
        out += md_table(["Result", "requests", "p50 ms", "p95 ms", "p99 ms"], rows)

    if "failures" in s:
        r = s["failures"]
        out += ["## A model goes down (the primary fails for the middle half of the run)", ""]
        out += [
            "Two kinds of key send the same traffic: one may fall back to other models, the other",
            "is restricted to the model that is failing.",
            "",
        ]
        rows = []
        for row in r["timeline"]:
            w, n = row.get("with fallbacks", {}), row.get("without fallbacks", {})
            rows.append(
                [
                    f"{row['from_s']}-{row['to_s']}",
                    phase(row["from_s"], row["to_s"], r["outage_s"]),
                    fmt(w.get("success_pct"), 1),
                    fmt(w.get("p50_ms")),
                    fmt(n.get("success_pct"), 1),
                ]
            )
        out += md_table(
            [
                "Seconds",
                "Phase",
                "with fallbacks: success %",
                "p50 ms",
                "without fallbacks: success %",
            ],
            rows,
        )
        counters = r.get("gateway_counters", {})
        out += [
            f"- Failed provider calls (after retries): {counters.get('provider_failures', 0):.0f}",
            f"- Times the circuit opened: {counters.get('circuit_opened', 0):.0f}",
            f"- Requests answered by a fallback: {counters.get('fallbacks', 0):.0f}",
            "",
        ]
    return "\n".join(out)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the gateway benchmarks.")
    parser.add_argument("scenarios", nargs="*", help="scenarios to run (default: all)")
    parser.add_argument("--quick", action="store_true", help="short runs, for a smoke test")
    parser.add_argument("--list", action="store_true", help="list the scenarios and exit")
    args = parser.parse_args()

    if args.list:
        print("\n".join(SCENARIOS))
        return
    chosen = args.scenarios or list(SCENARIOS)
    unknown = [name for name in chosen if name not in SCENARIOS]
    if unknown:
        sys.exit(f"Unknown scenarios: {unknown}. Choices: {list(SCENARIOS)}")
    if not ADMIN_KEY:
        sys.exit("Set ADMIN_API_KEY first, for example: set -a; source .env; set +a")

    RESULTS.mkdir(exist_ok=True)
    keys = create_keys()
    preflight(keys)

    summary_path = RESULTS / "summary.json"
    summary = {"scenarios": {}}
    if summary_path.exists():
        summary = json.loads(summary_path.read_text())
    for name in chosen:
        summary["scenarios"][name] = run_scenario(name, SCENARIOS[name], keys, args.quick)
        if name == "failures":
            settle_breaker(keys)

    summary["generated"] = datetime.now(UTC).isoformat(timespec="seconds")
    summary["environment"] = (
        f"{platform.system()} {platform.release()}, {os.cpu_count()} CPUs, "
        f"Python {platform.python_version()}, one gateway worker in Docker, "
        f"Locust and the gateway on the same machine; run {summary['generated']}"
    )
    summary_path.write_text(json.dumps(summary, indent=2))
    report = render(summary)
    (RESULTS / "summary.md").write_text(report)
    print("\n" + report)


if __name__ == "__main__":
    main()
