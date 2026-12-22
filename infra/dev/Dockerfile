# Окружение разработки Studyflow — как на ВМ `studyflow`: Ubuntu 26.04, Node 22, PostgreSQL 18 и Python 3 из apt, uv 0.13.8.
# Собирается и запускается скриптом infra/dev/env-up.sh; код проекта не копируется, а подключается томом в /work.
FROM ubuntu:26.04

ENV DEBIAN_FRONTEND=noninteractive LANG=C.UTF-8 LC_ALL=C.UTF-8
RUN apt-get -o Acquire::Retries=5 update \
 && apt-get install -y --no-install-recommends nodejs postgresql-18 python3 curl ca-certificates \
 && rm -rf /var/lib/apt/lists/* \
 && sed -i 's/^port = .*/port = 5432/' /etc/postgresql/18/main/postgresql.conf # при сборке в сети машины, где 5432 занят, apt выбрал бы 5433
COPY --from=ghcr.io/astral-sh/uv:0.13.8 /uv /uvx /usr/local/bin/

# Python — системный, как на ВМ; окружение пакетов — вне папки проекта, чтобы не путаться с .venv машины разработчика.
ENV UV_PYTHON=/usr/bin/python3 UV_PYTHON_DOWNLOADS=never UV_PROJECT_ENVIRONMENT=/venv UV_CACHE_DIR=/uv-cache \
    UV_LINK_MODE=copy STUDYFLOW_DEV_CONTAINER=1
WORKDIR /work
CMD ["bash"]
