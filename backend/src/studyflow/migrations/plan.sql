-- Studyflow, этап «расписание»: данные планировщика (ARCHITECTURE §2.1–2.2).
-- Только добавляет: таблицы planners, tasks, rules, events, schedules и столбец turns.trace.
-- Таблицы и данные этапа «чат» не меняются, поэтому откат версии кода данные не ломает.
--
-- Как менять этот файл. migrate.py применяет файл один раз, в одной транзакции, и больше его не читает:
-- правка уже применённой миграции до базы не дойдёт. После первого запуска сервиса на dev-БД схему
-- меняют только новым файлом миграции (имя — в конец `ORDER` в migrate.py) либо пересоздают dev-БД (DROP DATABASE studyflow;
-- CREATE DATABASE studyflow — данные там тестовые).
--
-- Границы в CHECK повторяют planner/limits.py (ID_MAX, TITLE_MAX, …) и меняются вместе с ним:
-- tests/test_planner_store.py сверяет каждую границу с константой. Диапазоны бизнес-правил проверяют
-- инструменты, схема — последний рубеж.
--
-- Идентификаторы T<n>, R<n>, E<n> — число num, уникальное в пределах пользователя (PRIMARY KEY
-- (user_id, num) — это и есть UNIQUE (user_id, num)). Счётчики next_* в planners только растут, поэтому
-- номер удалённой задачи не достаётся новой, даже когда сама задача давно стёрта.

-- Профиль планировщика: одна строка на пользователя. Строка появляется при первой фиксации правок
-- либо при первой записи пояса; у пользователя без строки состояние — «по умолчанию» (revision 0).
CREATE TABLE planners (
    user_id            text    PRIMARY KEY,
    -- растёт на 1 при каждой зафиксированной правке любых данных планировщика
    revision           bigint  NOT NULL DEFAULT 0
                       CONSTRAINT planners_revision_nonneg CHECK (revision >= 0),
    timezone           text    NOT NULL
                       CONSTRAINT planners_timezone_len CHECK (char_length(timezone) BETWEEN 1 AND 64),
    -- откуда пояс; по возрастанию силы: default < browser < user (ARCHITECTURE §3.2)
    timezone_source    text    NOT NULL DEFAULT 'default'
                       CONSTRAINT planners_timezone_source_enum CHECK (timezone_source IN ('default', 'browser', 'user')),
    -- недельный шаблон: {"1": [["17:00", "21:00"]], …, "7": []}; ключ — ISO-день недели
    work_hours         jsonb   NOT NULL
                       CONSTRAINT planners_work_hours_object CHECK (jsonb_typeof(work_hours) = 'object'),
    work_hours_default boolean NOT NULL DEFAULT true,
    -- формулы БРС по предметам: {ключ предмета: {"course": …, "formula": {…}}}
    grading            jsonb   NOT NULL DEFAULT '{}'::jsonb
                       CONSTRAINT planners_grading_object CHECK (jsonb_typeof(grading) = 'object'),
    -- счётчики идентификаторов: «следующий номер», 1…1 000 000 (ID_MAX + 1)
    next_task          integer NOT NULL DEFAULT 1
                       CONSTRAINT planners_next_task_range CHECK (next_task BETWEEN 1 AND 1000000),
    next_rule          integer NOT NULL DEFAULT 1
                       CONSTRAINT planners_next_rule_range CHECK (next_rule BETWEEN 1 AND 1000000),
    next_event         integer NOT NULL DEFAULT 1
                       CONSTRAINT planners_next_event_range CHECK (next_event BETWEEN 1 AND 1000000),
    next_version       integer NOT NULL DEFAULT 1
                       CONSTRAINT planners_next_version_range CHECK (next_version >= 1),
    -- почему сохранённое расписание не соответствует данным
    stale_reason       text
                       CONSTRAINT planners_stale_reason_enum CHECK (stale_reason IN ('rebuild_failed', 'timezone_changed'))
);

-- Задачи. Удаление мягкое: status = 'deleted' и deleted_at; через 30 дней строку стирает фиксация
-- правок (store.py), а читать удалённые для восстановления можно только свежие.
CREATE TABLE tasks (
    user_id         text         NOT NULL REFERENCES planners (user_id) ON DELETE CASCADE,
    num             integer      NOT NULL
                    CONSTRAINT tasks_num_range CHECK (num BETWEEN 1 AND 999999),
    title           text         NOT NULL
                    CONSTRAINT tasks_title_len CHECK (char_length(title) BETWEEN 1 AND 120),
    course          text
                    CONSTRAINT tasks_course_len CHECK (char_length(course) <= 40),
    kind            text
                    CONSTRAINT tasks_kind_len CHECK (char_length(kind) <= 24),
    duration_min    integer      NOT NULL
                    CONSTRAINT tasks_duration_range CHECK (duration_min BETWEEN 5 AND 12000),
    done_min        integer      NOT NULL DEFAULT 0
                    CONSTRAINT tasks_done_nonneg CHECK (done_min >= 0),
    deadline        timestamptz,
    late_allowed    boolean      NOT NULL DEFAULT false,
    late_percent    integer      NOT NULL DEFAULT 0
                    CONSTRAINT tasks_late_percent_range CHECK (late_percent BETWEEN 0 AND 100),
    not_before      timestamptz,
    points          numeric(9,2)
                    CONSTRAINT tasks_points_nonneg CHECK (points >= 0),
    priority        text         NOT NULL DEFAULT 'normal'
                    CONSTRAINT tasks_priority_enum CHECK (priority IN ('low', 'normal', 'high', 'must')),
    splittable      boolean      NOT NULL DEFAULT false,
    min_session_min integer
                    CONSTRAINT tasks_min_session_positive CHECK (min_session_min >= 1),
    max_session_min integer
                    CONSTRAINT tasks_max_session_positive CHECK (max_session_min >= 1),
    depends_on      integer[]    NOT NULL DEFAULT '{}',
    status          text         NOT NULL DEFAULT 'active'
                    CONSTRAINT tasks_status_enum CHECK (status IN ('active', 'done', 'deleted')),
    completed_at    timestamptz,
    deleted_at      timestamptz,
    created_at      timestamptz,
    PRIMARY KEY (user_id, num),
    CONSTRAINT tasks_session_order CHECK (min_session_min IS NULL OR max_session_min IS NULL OR min_session_min <= max_session_min),
    -- без момента удаления задачу нельзя ни вернуть «свежей», ни стереть по сроку
    CONSTRAINT tasks_deleted_has_time CHECK (status <> 'deleted' OR deleted_at IS NOT NULL),
    CONSTRAINT tasks_no_self_dependency CHECK (NOT (num = ANY (depends_on)))
);
CREATE INDEX tasks_user_status ON tasks (user_id, status);
-- «последние удалённые» и стирание по сроку идут по этому индексу
CREATE INDEX tasks_deleted ON tasks (user_id, deleted_at DESC, num DESC) WHERE status = 'deleted';

-- Правила. spec — проверенное каноническое дерево (ARCHITECTURE §4); text строит сервер.
CREATE TABLE rules (
    user_id text    NOT NULL REFERENCES planners (user_id) ON DELETE CASCADE,
    num     integer NOT NULL
            CONSTRAINT rules_num_range CHECK (num BETWEEN 1 AND 999999),
    spec    jsonb   NOT NULL
            CONSTRAINT rules_spec_has_op CHECK (jsonb_typeof(spec) = 'object' AND COALESCE(jsonb_typeof(spec -> 'op'), '') = 'string'),
    hard    boolean NOT NULL DEFAULT true,
    weight  integer NOT NULL DEFAULT 5
            CONSTRAINT rules_weight_range CHECK (weight BETWEEN 1 AND 10),
    enabled boolean NOT NULL DEFAULT true,
    text    text    NOT NULL DEFAULT '',
    PRIMARY KEY (user_id, num)
);

-- Занятое время: либо еженедельное (weekdays), либо разовое (date) — ровно одно из двух.
-- time_from / time_to — местное время «ЧЧ:ММ» (конец допускает 24:00); текст сравнивается как строка.
CREATE TABLE events (
    user_id    text       NOT NULL REFERENCES planners (user_id) ON DELETE CASCADE,
    num        integer    NOT NULL
               CONSTRAINT events_num_range CHECK (num BETWEEN 1 AND 999999),
    title      text       NOT NULL
               CONSTRAINT events_title_len CHECK (char_length(title) BETWEEN 1 AND 80),
    time_from  text       NOT NULL
               CONSTRAINT events_time_from_format CHECK (time_from ~ '^([01][0-9]|2[0-3]):[0-5][0-9]$'),
    time_to    text       NOT NULL
               CONSTRAINT events_time_to_format CHECK (time_to ~ '^(([01][0-9]|2[0-3]):[0-5][0-9]|24:00)$'),
    weekdays   smallint[],
    date       date,
    valid_from date,
    valid_to   date,
    PRIMARY KEY (user_id, num),
    CONSTRAINT events_time_order CHECK (time_from < time_to),
    CONSTRAINT events_weekly_xor_date CHECK ((weekdays IS NULL) <> (date IS NULL)),
    CONSTRAINT events_weekdays_valid CHECK (
        weekdays IS NULL
        OR (cardinality(weekdays) BETWEEN 1 AND 7 AND weekdays <@ ARRAY[1, 2, 3, 4, 5, 6, 7]::smallint[])
    ),
    CONSTRAINT events_valid_order CHECK (valid_from IS NULL OR valid_to IS NULL OR valid_from <= valid_to)
);

-- Версии расписания: неизменяемые строки. «Текущая» — с наибольшим version; хранятся последние
-- schedule_keep_versions (по умолчанию 20), старые стирает та же фиксация, что пишет новую.
-- Отдельный индекс (user_id, version DESC) не нужен: «последняя версия» и max(version) идут
-- обратным обходом индекса первичного ключа.
CREATE TABLE schedules (
    user_id       text        NOT NULL REFERENCES planners (user_id) ON DELETE CASCADE,
    version       integer     NOT NULL
                  CONSTRAINT schedules_version_positive CHECK (version >= 1),
    turn_id       text,       -- ход, который построил версию (без внешнего ключа: версия переживает чат)
    built_at      timestamptz NOT NULL,
    timezone      text        NOT NULL
                  CONSTRAINT schedules_timezone_len CHECK (char_length(timezone) BETWEEN 1 AND 64),
    horizon_start timestamptz NOT NULL,
    horizon_end   timestamptz NOT NULL,
    -- [{"task": 12, "start": "…Z", "end": "…Z"}]
    items         jsonb       NOT NULL
                  CONSTRAINT schedules_items_array CHECK (jsonb_typeof(items) = 'array'),
    -- кто не поместился и почему, опоздания, нарушенные мягкие правила, баллы
    report        jsonb       NOT NULL
                  CONSTRAINT schedules_report_object CHECK (jsonb_typeof(report) = 'object'),
    -- статус, время, размеры модели; без текстов пользователя
    solver        jsonb       NOT NULL
                  CONSTRAINT schedules_solver_object CHECK (jsonb_typeof(solver) = 'object'),
    -- условие, по которому построено расписание (для воспроизведения); до сотен КиБ,
    -- load_planner его не читает
    problem       jsonb
                  CONSTRAINT schedules_problem_object CHECK (jsonb_typeof(problem) = 'object'),
    input_hash    text        NOT NULL,
    PRIMARY KEY (user_id, version),
    CONSTRAINT schedules_horizon_order CHECK (horizon_end > horizon_start)
);

-- Трасса инструментов хода (ARCHITECTURE §8.3): сообщения в формате API без размышлений.
-- NULL — инструментов не было; видимых сообщений в messages по-прежнему две на ход.
ALTER TABLE turns ADD COLUMN trace jsonb
    CONSTRAINT turns_trace_array CHECK (jsonb_typeof(trace) = 'array');
