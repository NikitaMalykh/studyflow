#!/usr/bin/env bash
# Поднять сервер Studyflow внутри контейнера infra/dev/env-up.sh: PostgreSQL, сервер ЛЛМ, шлюз. Ctrl+C останавливает.
#
# Локальные настройки из infra/dev/.env имеют приоритет над dev.env.
set -euo pipefail
[ -n "${STUDYFLOW_DEV_CONTAINER:-}" ] || { echo "run.sh: запускайте внутри контейнера: infra/dev/env-up.sh infra/dev/run.sh" >&2; exit 1; }
cd /work
MODE="${LLM_MODE:-}" # LLM_MODE=fake из командной строки важнее файлов
set -a
. infra/dev/dev.env
if [ -f infra/dev/.env ]; then . infra/dev/.env; fi # свои значения, не в git
set +a
LLM_MODE="${MODE:-$LLM_MODE}"

# В сети машины порты контейнера — это порты машины: база на редком порту, шлюз — только для этой машины.
if [ "${STUDYFLOW_NETWORK:-bridge}" = host ]; then export PGPORT=54329 HOST=127.0.0.1; else export PGPORT=5432 HOST=0.0.0.0; fi
sed -i "s/^port = .*/port = $PGPORT/" /etc/postgresql/18/main/postgresql.conf # /etc у контейнера свой, в томе только данные
pg_ctlcluster 18 main status >/dev/null 2>&1 || pg_ctlcluster 18 main start
runuser -u postgres -- env PGPORT="$PGPORT" psql -q -v ON_ERROR_STOP=1 <<'SQL'
SELECT 'CREATE ROLE studyflow LOGIN PASSWORD ''studyflow''' WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'studyflow')\gexec
SELECT 'CREATE DATABASE studyflow OWNER studyflow' WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'studyflow')\gexec
SQL

export STUDYFLOW_ENV=dev AUTH_MODE=dev PORT="${STUDYFLOW_PORT:-3000}" \
  PUBLIC_ORIGIN="http://localhost:${STUDYFLOW_PORT:-3000}" \
  LISTEN_HOST=127.0.0.1 LISTEN_PORT=8100 LLM_SERVER_URL=http://127.0.0.1:8100 \
  DATABASE_URL="postgresql://studyflow:studyflow@127.0.0.1:$PGPORT/studyflow"
if [ "$LLM_MODE" = real ]; then
  : "${LLM_BASE_URL:?Укажите LLM_BASE_URL в infra/dev/.env}"
  : "${LLM_MODEL:?Укажите LLM_MODEL в infra/dev/.env}"
  : "${LLM_API_KEY:?Укажите LLM_API_KEY в infra/dev/.env}"
  echo "run.sh: модель $LLM_MODEL на $LLM_BASE_URL"
else
  echo "run.sh: модель — имитация (LLM_MODE=fake)"
fi

exec scripts/run.sh
