-- Заметки пользователя к задачам (PROTOCOL-V2 §4.11). Отдельная таблица: заметки не входят в данные планировщика —
-- не попадают в черновик хода, в фиксацию, в `planners.revision` и модели не видны. Граница длины повторяет
-- planner/limits.py (TASK_NOTE_MAX). Задачи записываются через INSERT … ON CONFLICT DO UPDATE, поэтому каскад
-- срабатывает только при окончательном стирании мягко удалённой задачи (через 30 дней).
CREATE TABLE task_notes (
    user_id    text        NOT NULL,
    num        integer     NOT NULL,
    note       text        NOT NULL CONSTRAINT task_notes_note_len CHECK (char_length(note) BETWEEN 1 AND 2000),
    updated_at timestamptz NOT NULL,
    PRIMARY KEY (user_id, num),
    FOREIGN KEY (user_id, num) REFERENCES tasks (user_id, num) ON DELETE CASCADE
);
