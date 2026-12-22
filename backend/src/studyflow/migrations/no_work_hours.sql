-- Настройка «часы занятий» убрана: время суток ограничивают правила (`no_work` / `only_work`) и занятое
-- время. Расписания, построенные в прежних часах, помечаются устаревшими — следующий ход их перестроит.
UPDATE planners p SET stale_reason = 'rebuild_failed', revision = revision + 1
WHERE EXISTS (SELECT 1 FROM schedules s WHERE s.user_id = p.user_id);

ALTER TABLE planners DROP COLUMN work_hours, DROP COLUMN work_hours_default;
