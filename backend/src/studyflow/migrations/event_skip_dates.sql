-- Даты, в которые еженедельное занятое время не действует: пользователь пропускает его в этот день.
ALTER TABLE events ADD COLUMN skip_dates date[] NOT NULL DEFAULT '{}';
