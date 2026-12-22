#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")/.."
for cmd in node uv curl; do
  command -v "$cmd" >/dev/null || { echo "Требуется $cmd" >&2; exit 1; }
done
node -e 'process.exit(parseInt(process.versions.node) >= 22 ? 0 : 1)' || { echo "Требуется Node.js 22+" >&2; exit 1; }
if [[ -f .env ]]; then
  # Read data, never evaluate shell expressions from .env.
  while IFS= read -r -d '' pair; do
    key=${pair%%=*}
    if [[ ! -v $key ]]; then export "$pair"; fi
  done < <(node -e 'const env=require("node:util").parseEnv(require("node:fs").readFileSync(".env","utf8"));
    for (const [k,v] of Object.entries(env)) if (/^[A-Za-z_][A-Za-z0-9_]*$/.test(k)) process.stdout.write(k+"="+v+"\0")')
fi
if [[ ${STUDYFLOW_ENV:-dev} == dev ]]; then export LLM_MODE="${LLM_MODE:-fake}"; fi
export LLM_SERVER_URL="${LLM_SERVER_URL:-http://${LISTEN_HOST:-127.0.0.1}:${LISTEN_PORT:-8100}}"
case "${DATABASE_URL:-@127.0.0.1:5432/}" in
  *@127.0.0.1:5432/*|*@localhost:5432/*)
    if ! (exec 3<>/dev/tcp/127.0.0.1/5432) 2>/dev/null; then
      docker compose up -d --wait postgres
    fi ;;
esac
(cd backend && uv sync --locked --no-dev)
pids=()
cleanup() {
  if (( ${#pids[@]} )); then
    kill "${pids[@]}" 2>/dev/null || true
    wait || true
  fi
}
trap cleanup EXIT
trap 'exit 130' INT TERM
(cd backend && exec "${UV_PROJECT_ENVIRONMENT:-.venv}/bin/python" -m studyflow) &
pids+=("$!")
for _ in {1..90}; do
  if curl -fs -m 2 "$LLM_SERVER_URL/internal/health" >/dev/null; then break; fi
  kill -0 "${pids[0]}" 2>/dev/null || { echo "Backend не запущен" >&2; exit 1; }
  sleep 1
done
curl -fsS -m 2 "$LLM_SERVER_URL/internal/health" >/dev/null
node gateway/server.js &
pids+=("$!")
echo "Studyflow — ${PUBLIC_ORIGIN:-http://localhost:${PORT:-3000}}"
wait -n "${pids[@]}"
exit 1
