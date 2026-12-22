#!/usr/bin/env bash
# Запуск контейнера с окружением разработки Studyflow (как на сервере). Выполняется на своей машине, нужен только docker.
#
#   infra/dev/env-up.sh                 оболочка в контейнере; сервер поднимается командой infra/dev/run.sh
#   infra/dev/env-up.sh infra/dev/run.sh      сразу поднять сервер
#
# Переменные: STUDYFLOW_PORT — порт на своей машине (по умолчанию 3000), адрес — http://localhost:<порт>;
# STUDYFLOW_NETWORK=host|bridge — сеть контейнера (по умолчанию выбирается сама, см. ниже); LLM_MODE=fake — без модели.
set -euo pipefail
ROOT="$(cd "$(dirname "$(readlink -f "$0")")/../.." && pwd)"
IMAGE=studyflow-dev
PORT="${STUDYFLOW_PORT:-3000}"

echo "env-up.sh: сборка образа $IMAGE (первый раз — несколько минут)"
docker build --network host -q -t "$IMAGE" "$ROOT/infra/dev" >/dev/null # сеть машины: сборка не зависит от сети контейнеров

# Обычная сеть Docker (bridge) отделяет контейнер от машины. Но бывает, что из неё нет выхода в интернет (VPN забирает
# трафик контейнеров) — тогда сервер не достучится до модели и PyPI. Проверяем и в этом случае берём сеть машины.
NETWORK="${STUDYFLOW_NETWORK:-}"
if [ -z "$NETWORK" ]; then
  if docker run --rm "$IMAGE" timeout 5 getent hosts pypi.org >/dev/null 2>&1; then NETWORK=bridge; else
    NETWORK=host
    echo "env-up.sh: из обычной сети Docker нет выхода в интернет — контейнер запускается в сети машины" >&2
  fi
fi
if [ "$NETWORK" = host ]; then
  NET_ARGS=(--network host)
else
  NET_ARGS=(-p "127.0.0.1:$PORT:$PORT" --add-host=host.docker.internal:host-gateway)
fi

# Тома: база, окружение Python и кэш uv переживают перезапуск контейнера. Удалить: docker volume rm studyflow-dev-{pg,venv,uv}
TTY=(); [ -t 0 ] && TTY=(-it) # без терминала (CI, фон) — без -it
exec docker run --rm "${TTY[@]}" --init --name studyflow-dev "${NET_ARGS[@]}" \
  -v "$ROOT:/work" \
  -v studyflow-dev-pg:/var/lib/postgresql \
  -v studyflow-dev-venv:/venv \
  -v studyflow-dev-uv:/uv-cache \
  -e STUDYFLOW_PORT="$PORT" -e STUDYFLOW_NETWORK="$NETWORK" -e LLM_MODE \
  "$IMAGE" "${@:-bash}"
