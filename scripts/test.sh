#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")/.."
node --test gateway/tests/*.test.js
cd backend
uv sync --locked
uv run --no-sync pytest -q tests/unit tests/solver

# Only this temporary PostgreSQL instance may be used for integration tests.
db=$(docker run --rm -d --tmpfs /var/lib/postgresql -p 127.0.0.1::5432 \
  -e POSTGRES_USER=studyflow -e POSTGRES_PASSWORD=studyflow \
  -e POSTGRES_DB=studyflow_test postgres:18)
trap 'docker stop "$db" >/dev/null' EXIT
port=$(docker port "$db" 5432/tcp)
export STUDYFLOW_TEST_URL="postgresql://studyflow:studyflow@$port/studyflow_test"
for _ in {1..60}; do
  if docker exec "$db" pg_isready -h 127.0.0.1 -U studyflow -d studyflow_test >/dev/null; then break; fi
  sleep 1
done
docker exec "$db" pg_isready -h 127.0.0.1 -U studyflow -d studyflow_test
uv run --no-sync pytest -q tests/integration
