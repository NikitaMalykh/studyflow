-- Приоритет занятого времени (0…20): насколько нежелательно ставить задачу поверх события. 20 — нельзя
-- (прежнее поведение, оно же значение для уже записанных событий), 0 — время считается свободным.
ALTER TABLE events ADD COLUMN priority smallint NOT NULL DEFAULT 20
    CONSTRAINT events_priority_range CHECK (priority BETWEEN 0 AND 20);
