# Benchmark results

_Linux 6.18.58.1-microsoft-standard-WSL2, 16 CPUs, Python 3.14.4, one gateway worker in Docker, Locust and the gateway on the same machine; run 2026-12-15T10:02:54+00:00_

These numbers measure the gateway itself, against a fake provider that answers after a
fixed delay. They are not the speed of Groq or Gemini, and the load generator shares
the machine with the gateway, so treat them as a floor, not a production figure.

## Overhead of the gateway (10 concurrent users, provider delay 100 ms)

| Setup | req/s | p50 ms | p95 ms | p99 ms | failures |
|---|---|---|---|---|---|
| Direct to the provider | 93.1 | 104.4 | 115.0 | 136.1 | 0 |
| Through the gateway | 73.8 | 127.9 | 192.7 | 246.6 | 0 |
| Gateway with limits and budget on | 66.9 | 143.0 | 209.9 | 263.2 | 0 |

- Gateway overhead at p50: **23.5 ms**
- Gateway overhead at p95: **77.7 ms**
- Added by limits, quota and budget checks (p50): **15.1 ms**

## Throughput of one worker (100 concurrent users)

| req/s | p50 ms | p95 ms | p99 ms | failures | sent | usage rows written |
|---|---|---|---|---|---|---|
| 115.8 | 563.3 | 2,633.9 | 4,127.8 | 0 | 4,522 | 4,620 |

## Streaming (provider: 100 ms to the first chunk, 10 ms between chunks)

| Setup | first chunk p50 ms | first chunk p95 ms | whole answer p50 ms | p95 ms |
|---|---|---|---|---|
| Direct to the provider | 104.2 | 106.5 | 316.2 | 322.6 |
| Through the gateway | 162.0 | 199.0 | 381.5 | 424.9 |

## Exact cache (20 distinct deterministic prompts, 10 users)

- Requests sent: **15,512**, provider calls: **20** (99.9% avoided)
- Hit ratio (hits and coalesced): **99.9%**
- Spent 160 micro-USD, saved 123,968 micro-USD (99.9% of what it would have cost)

| Result | requests | p50 ms | p95 ms | p99 ms |
|---|---|---|---|---|
| cache miss | 20 | 205.1 | 271.9 | 271.9 |
| cache coalesced | 15 | 125.4 | 271.2 | 271.2 |
| cache hit | 15,477 | 23.4 | 36.2 | 46.9 |

## A model goes down (the primary fails for the middle half of the run)

Two kinds of key send the same traffic: one may fall back to other models, the other
is restricted to the model that is failing.

| Seconds | Phase | with fallbacks: success % | p50 ms | without fallbacks: success % |
|---|---|---|---|---|
| 0-10 | healthy | 100.0 | 115 | 100.0 |
| 10-20 | healthy | 100.0 | 117 | 100.0 |
| 20-30 | healthy | 100.0 | 114 | 100.0 |
| 30-40 | primary down | 100.0 | 114 | 0.0 |
| 40-50 | primary down | 100.0 | 113 | 0.0 |
| 50-60 | primary down | 100.0 | 115 | 0.0 |
| 60-70 | primary down | 100.0 | 116 | 0.0 |
| 70-80 | primary down | 100.0 | 118 | 0.0 |
| 80-90 | primary down | 100.0 | 114 | 0.0 |
| 90-100 | primary restored | 100.0 | 115 | 61.6 |
| 100-110 | primary restored | 100.0 | 116 | 100.0 |
| 110-120 | primary restored | 100.0 | 119 | 100.0 |

- Failed provider calls (after retries): 23
- Times the circuit opened: 2
- Requests answered by a fallback: 1936
