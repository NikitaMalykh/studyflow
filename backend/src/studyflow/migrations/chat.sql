-- Studyflow, этап «чат»: чаты, ходы, сообщения, вложения.
-- Схемой владеет llm-server; шлюзу БД не нужна.

-- Чат пользователя. Активный чат один (частичный уникальный индекс); схема допускает архивирование
-- и несколько чатов позже, ничего переделывать не придётся.
CREATE TABLE chats (
    id           bigserial   PRIMARY KEY,
    user_id      text        NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    archived_at  timestamptz,
    -- id первого сообщения, входящего в контекст модели. Сдвигается скачком, когда история
    -- перестаёт помещаться в бюджет, чтобы начало запроса оставалось стабильным (кэш префикса).
    window_start bigint
);
CREATE UNIQUE INDEX chats_one_active_per_user ON chats (user_id) WHERE archived_at IS NULL;

-- Ход = сообщение пользователя + ответ ассистента. Записывается только после ответа модели.
-- Первичный ключ — UUID, выданный при создании хода: повторная запись того же хода (после сбоя
-- связи с БД) безвредна.
CREATE TABLE turns (
    id            uuid        PRIMARY KEY,
    chat_id       bigint      NOT NULL REFERENCES chats (id) ON DELETE CASCADE,
    client_msg_id uuid        NOT NULL,   -- ключ идемпотентности от клиента
    status        text        NOT NULL CHECK (status IN ('done', 'cancelled', 'length')),
    model         text,
    usage         jsonb,
    created_at    timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX turns_client_msg ON turns (chat_id, client_msg_id);

-- Сообщения в формате OpenAI: `content` — строка либо список частей; картинки в частях
-- ссылаются на вложения как attachment://<uuid>. Размышления модели не хранятся.
CREATE TABLE messages (
    id         bigserial   PRIMARY KEY,
    chat_id    bigint      NOT NULL REFERENCES chats (id) ON DELETE CASCADE,
    turn_id    uuid        NOT NULL REFERENCES turns (id) ON DELETE CASCADE,
    role       text        NOT NULL,
    content    jsonb       NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX messages_chat_id ON messages (chat_id, id);
CREATE INDEX messages_turn ON messages (turn_id);

-- Картинки: уже перекодированный JPEG. Пишутся той же транзакцией, что и ход,
-- поэтому «осиротевших» файлов не бывает.
CREATE TABLE attachments (
    id       uuid    PRIMARY KEY,
    chat_id  bigint  NOT NULL REFERENCES chats (id) ON DELETE CASCADE,
    turn_id  uuid    NOT NULL REFERENCES turns (id) ON DELETE CASCADE,
    mime     text    NOT NULL,
    width    integer NOT NULL,
    height   integer NOT NULL,
    data     bytea   NOT NULL
);
ALTER TABLE attachments ALTER COLUMN data SET STORAGE EXTERNAL;  -- JPEG уже сжат
CREATE INDEX attachments_chat ON attachments (chat_id);
CREATE INDEX attachments_turn ON attachments (turn_id);
