#!/usr/bin/env bash
# Обновление Studyflow на ВМ `studyflow` из коммита этого репозитория. Запускается с машины разработки.
#
#   infra/deploy/update-release.sh HEAD user@server.example.com
#
# Что делает: собирает архив коммита (`git archive`: рабочая копия с незакоммиченными правками не попадает); на ВМ снимает
# резервную копию БД, ставит код в /opt/studyflow-new с новым окружением Python (`uv sync --frozen --no-dev --no-editable
# --compile-bytecode`), проверяет его без запуска служб, на ≈ 15 секунд останавливает службы, подменяет каталог
# /opt/studyflow, запускает службы и проверяет их здоровье. Если llm-server не поднялся — возвращает прежнюю версию.
# Прежняя версия остаётся в /opt/studyflow-prev-<коммит>, копии БД — в /var/backups/studyflow (0700, только root).
#
# Секреты не читаются и не печатаются: /etc/studyflow/*.env не открываются (файл llm.planner.env с настройками
# планировщика создаётся только если его нет), журнал службы фильтруется. Миграции БД службы применяют сами при запуске
# (аддитивные, под консультативной блокировкой). Откат на ходу: PLANNER_ENABLED=0 в /etc/studyflow/llm.planner.env и
# `systemctl restart studyflow-llm` возвращает поведение этапа «чат» без смены кода.
set -euo pipefail

REV="${1:-HEAD}"
TARGET="${2:?Укажите SSH-адрес вторым аргументом после коммита}"
[[ "$TARGET" != -* ]] || { echo "Некорректный SSH-адрес" >&2; exit 1; }
cd "$(git rev-parse --show-toplevel)"
COMMIT="$(git rev-parse --short "$REV")"
if [ -n "$(git status --porcelain -- backend frontend gateway infra)" ]; then
  echo "предупреждение: в каталогах приложения или infra/ есть незакоммиченные изменения: в архив попадёт только коммит $COMMIT" >&2
fi

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
ARCHIVE="$WORK/studyflow-$COMMIT.tar.gz"
git archive --format=tar.gz --prefix=release/ "$COMMIT" backend frontend gateway infra > "$ARCHIVE"
echo "коммит $COMMIT, архив $(du -h "$ARCHIVE" | cut -f1)"

ssh -o BatchMode=yes "$TARGET" 'mkdir -p releases'
scp -q -o BatchMode=yes "$ARCHIVE" "$TARGET:releases/"

# Остальное выполняется на ВМ от root (у пользователя master там sudo без пароля).
ssh -o BatchMode=yes "$TARGET" 'sudo bash -s -- '"$COMMIT"' "$(readlink -f releases/studyflow-'"$COMMIT"'.tar.gz)"' <<'REMOTE'
set -euo pipefail
export LC_ALL=C.UTF-8 UV_PYTHON_DOWNLOADS=never
cd /
COMMIT="$1"; ARCHIVE="$2"
CUR=/opt/studyflow; NEW=/opt/studyflow-new
OLD_COMMIT="$(cat "$CUR/COMMIT" 2>/dev/null || echo unknown)"
PREV="/opt/studyflow-prev-$OLD_COMMIT"
BACKUPS=/var/backups/studyflow
say() { printf '\n== %s\n' "$*"; }
safe_journal() { journalctl -u "$1" --since "-3min" --no-pager -o cat 2>/dev/null | grep -viE 'key|token|password|secret|postgresql://' | tail -"${2:-25}" || true; }

say "предпроверки"
for unit in studyflow-llm studyflow-gateway postgresql; do
  systemctl is-active --quiet "$unit" || { echo "служба $unit не активна: обновлять нечего или сначала почините её" >&2; exit 1; }
done
curl -fs -m 5 http://127.0.0.1:8100/internal/health >/dev/null
echo "службы активны, версия сейчас: $OLD_COMMIT"
[ ! -e "$PREV" ] || { echo "каталог $PREV уже есть: уберите или переименуйте его" >&2; exit 1; }
rm -rf "$NEW" "/opt/studyflow-failed-$COMMIT"

say "резервная копия базы"
install -d -m 0700 "$BACKUPS"
BACKUP="$BACKUPS/studyflow-$(date +%Y%m%d-%H%M%S)-before-$COMMIT.sql.gz"
( umask 077; runuser -u postgres -- pg_dump studyflow | gzip > "$BACKUP" )
test -s "$BACKUP"
echo "копия: $BACKUP, $(stat -c %s "$BACKUP") байт"

say "код и окружение Python в $NEW"
mkdir "$NEW"
tar -xzf "$ARCHIVE" -C "$NEW" --strip-components=1
echo "$COMMIT" > "$NEW/COMMIT"
chown -R root:root "$NEW"
( cd "$NEW/backend" && uv sync --frozen --no-dev --no-editable --compile-bytecode --python /usr/bin/python3 2>&1 | tail -4 )

say "проверка нового окружения без запуска служб"
runuser -u studyflow -- "$NEW/backend/.venv/bin/python" - <<'PY'
import sys
import studyflow.core.app, studyflow.chat.turns, studyflow.solver.solve  # noqa: F401
import ortools
from ortools.sat.python import cp_model

model = cp_model.CpModel()
x = model.new_int_var(0, 10, "x")
model.add(x >= 3)
model.minimize(x)
solver = cp_model.CpSolver()
status = solver.solve(model)
assert status == cp_model.OPTIMAL and solver.value(x) == 3, status
print(f"python {sys.version.split()[0]}, ortools {ortools.__version__}: импорт и тестовое решение в порядке")
PY
test -f "$NEW/gateway/server.js" && test -f "$NEW/frontend/protected/main.html"
node --check "$NEW/gateway/server.js"

say "настройки службы"
if [ ! -e /etc/studyflow/llm.planner.env ]; then
  install -m 0640 -o root -g studyflow "$NEW/infra/deploy/llm.planner.env.example" /etc/studyflow/llm.planner.env
  echo "создан /etc/studyflow/llm.planner.env (PLANNER_ENABLED=1, LLM_REASONING=low)"
else
  echo "/etc/studyflow/llm.planner.env уже есть: не трогаю"
fi
install -d -m 0700 "$BACKUPS"
for unit in studyflow-llm studyflow-gateway; do # пути к коду записаны в юнитах: ставятся и откатываются вместе с кодом
  cp "/etc/systemd/system/$unit.service" "$BACKUPS/$unit.service.$OLD_COMMIT"
  install -m 0644 "$NEW/infra/systemd/$unit.service" "/etc/systemd/system/$unit.service"
done

rollback() {
  trap - ERR # сбой внутри отката не должен запускать его снова
  echo "!! откат на версию $OLD_COMMIT" >&2
  systemctl stop studyflow-gateway studyflow-llm || true
  # Прежняя версия уже переименована; новая могла и не встать на место (сбой второго mv).
  if [ -d "$PREV" ]; then
    if [ -e "$CUR" ]; then mv "$CUR" "/opt/studyflow-failed-$COMMIT"; fi
    mv "$PREV" "$CUR"
  fi
  for unit in studyflow-llm studyflow-gateway; do
    install -m 0644 "$BACKUPS/$unit.service.$OLD_COMMIT" "/etc/systemd/system/$unit.service"
  done
  systemctl daemon-reload
  systemctl start studyflow-llm studyflow-gateway || true
  safe_journal studyflow-llm 40 >&2
  exit 1
}

say "подмена версии (службы остановлены)"
# От остановки служб до проверки здоровья любой сбой команды (set -e) — откат, а не выход с выключенными службами.
trap 'echo "сбой команды «$BASH_COMMAND» после остановки служб" >&2; rollback' ERR
systemctl stop studyflow-gateway studyflow-llm
mv "$CUR" "$PREV"
mv "$NEW" "$CUR"
# Окружение собрано в $NEW: пакеты studyflow и studyflow.solver скопированы в .venv (обычная установка), но в служебных
# файлах окружения остаётся абсолютный путь к $NEW. После переименования его нужно поправить.
grep -rIl --exclude-dir=__pycache__ "$NEW" "$CUR/backend/.venv/lib" "$CUR/backend/.venv/bin" 2>/dev/null \
  | while read -r file; do sed -i "s#$NEW#$CUR#g" "$file"; done || true
if ! runuser -u studyflow -- "$CUR/backend/.venv/bin/python" - <<'PY'
import studyflow, studyflow.core.app, studyflow.solver.solve  # noqa: F401
from studyflow.core.migrate import default_migrations_dir

assert studyflow.__file__.startswith("/opt/studyflow/backend/.venv/"), studyflow.__file__
assert default_migrations_dir().is_dir(), default_migrations_dir()
print("импорт из", studyflow.__file__, "; миграции:", sorted(p.name for p in default_migrations_dir().glob("*.sql")))
PY
then
  echo "новое окружение не импортируется из $CUR: откат до запуска служб" >&2
  rollback
fi
systemctl daemon-reload
systemctl start studyflow-llm
HEALTH=""
for _ in $(seq 1 45); do
  if HEALTH="$(curl -fs -m 3 http://127.0.0.1:8100/internal/health 2>/dev/null)"; then break; fi
  HEALTH=""; sleep 1
done
[ -n "$HEALTH" ] || { echo "llm-server не ответил на /internal/health за 45 с" >&2; rollback; }
echo "llm-server: $HEALTH"
systemctl start studyflow-gateway
GATEWAY=""
for _ in $(seq 1 20); do
  if GATEWAY="$(curl -fs -m 3 http://127.0.0.1:3000/healthz 2>/dev/null)"; then break; fi
  GATEWAY=""; sleep 1
done
[ -n "$GATEWAY" ] || { echo "шлюз не ответил на /healthz за 20 с" >&2; rollback; }
echo "шлюз: $GATEWAY"
trap - ERR

say "итог"
systemctl is-active studyflow-llm studyflow-gateway postgresql | tr '\n' ' '; echo
systemctl show studyflow-llm -p MemoryMax -p MemoryCurrent | tr '\n' ' '; echo
runuser -u postgres -- psql -d studyflow -At -c "select 'миграции: ' || string_agg(version, ', ' order by version) from schema_migrations"
echo "--- журнал llm-server (последние минуты, без секретов)"; safe_journal studyflow-llm 25
echo "--- журнал шлюза"; safe_journal studyflow-gateway 8
echo; echo "версия $COMMIT развёрнута; прежняя — $PREV; копия БД — $BACKUP"
REMOTE
