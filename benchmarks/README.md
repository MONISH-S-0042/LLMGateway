# Benchmarks

Measures the gateway itself against a fake provider: what it adds to every request, how many
requests one worker handles, what the cache saves, and what happens when a model goes down.

## Run

1. Stop anything that uses port 8000 (for example `uvicorn --reload`).
2. Create the benchmark database once:
   `docker compose exec postgres psql -U gateway -d gateway -c "create database gateway_bench;"`
3. Start the gateway and the fake provider in benchmark mode (the real API keys are replaced):
   `docker compose -f docker-compose.yml -f benchmarks/docker-compose.bench.yml --profile app up -d --build`
4. Install the tools in a separate environment:
   `python3 -m venv .venv-bench && .venv-bench/bin/pip install -r benchmarks/requirements.txt`
5. Run (about 10 minutes; add `--quick` for a 3 minute smoke run):
   `set -a; source .env; set +a; .venv-bench/bin/python benchmarks/run_benchmarks.py`

Results are written to `benchmarks/results/summary.md` and `summary.json`.

## Go back to normal

`docker compose -f docker-compose.yml -f benchmarks/docker-compose.bench.yml --profile app rm -sf gateway bench-provider`
`docker compose --profile app up -d gateway`

## Read the numbers with care

Everything runs on one machine, so the load generator, the gateway, Postgres and Redis compete
for the same CPUs. Absolute numbers depend on that machine; the comparisons (direct against
through the gateway, miss against hit, with against without fallbacks) are what matter.