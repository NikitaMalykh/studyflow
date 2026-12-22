import { normalizeUuid } from '../http/validate.js';

/** Имя часового пояса: 1–64 символа из [A-Za-z0-9_+\-/]. */
export const TZ_RE = /^[A-Za-z0-9_+\-/]{1,64}$/;

/** Номер задачи: «T» и 1–6 цифр без ведущего нуля. */
export const TASK_ID_RE = /^T[1-9][0-9]{0,5}$/;
/** Предел заметки к задаче в кодовых точках — как len() на сервере llm. */
export const TASK_NOTE_MAX = 2000;

const isObject = (v) => v !== null && typeof v === 'object' && !Array.isArray(v);
const isString = (v) => typeof v === 'string';

/** Отбрасываем лишние поля. Неверный тип или отсутствие обязательного поля приводит к 502. До первого расчёта schedule может быть null. */
export function shapePlan(b) {
  if (!isObject(b)) return null;
  if (!Number.isSafeInteger(b.revision) || b.revision < 0) return null;
  if (!isString(b.now) || !isString(b.timezone) || !isString(b.timezone_source)) return null;
  for (const key of ['tasks', 'rules', 'events', 'grading']) {
    if (!Array.isArray(b[key])) return null;
  }
  if (b.schedule !== null && !isObject(b.schedule)) return null; // undefined (поля нет) сюда тоже попадает
  return {
    revision: b.revision,
    now: b.now,
    timezone: b.timezone,
    timezone_source: b.timezone_source,
    tasks: b.tasks,
    rules: b.rules,
    events: b.events,
    grading: b.grading,
    schedule: b.schedule,
  };
}

/**
 * Тело POST /api/chat/confirm: turn_id и confirm_id — UUID, accept — булево.
 * Верхний регистр принимается и приводится к нижнему (как у «Стоп»). Лишние поля отбрасываются.
 * null — тело не подходит (400 bad_request).
 */
export function parseConfirmBody(data) {
  const turnId = normalizeUuid(data?.turn_id);
  const confirmId = normalizeUuid(data?.confirm_id);
  if (!turnId || !confirmId || typeof data.accept !== 'boolean') return null;
  return { turn_id: turnId, confirm_id: confirmId, accept: data.accept };
}

/** Тело PUT /api/plan/timezone: timezone — строка 1–64 символа из [A-Za-z0-9_+\-/]. null — 400 bad_request. */
export function parseTimezoneBody(data) {
  if (!isString(data?.timezone) || !TZ_RE.test(data.timezone)) return null;
  return { timezone: data.timezone };
}

/**
 * Тело PUT /api/plan/task-note: task по TASK_ID_RE, note — строка не длиннее TASK_NOTE_MAX кодовых точек
 * (пустая или из пробелов удаляет заметку — решает сервер llm). Лишние поля отбрасываются. null — 400 bad_request.
 */
export function parseTaskNoteBody(data) {
  if (!isString(data?.task) || !TASK_ID_RE.test(data.task) || !isString(data.note)) return null;
  if ([...data.note].length > TASK_NOTE_MAX) return null;
  return { task: data.task, note: data.note };
}

/** Ответ апстрима на подтверждение: всегда {"ok": true}. */
export function shapeConfirmResult(b) {
  return isObject(b) && b.ok === true ? { ok: true } : null;
}

/** Ответ 200 на запись пояса: берутся только ok, timezone, applied. */
export function shapeTimezoneResult(b) {
  if (!isObject(b) || b.ok !== true || !isString(b.timezone) || !TZ_RE.test(b.timezone) || typeof b.applied !== 'boolean') {
    return null;
  }
  return { ok: true, timezone: b.timezone, applied: b.applied };
}

/** Ответ 200 на запись заметки: берутся только ok, task, note (пустая строка — заметка удалена). */
export function shapeTaskNoteResult(b) {
  if (!isObject(b) || b.ok !== true || !isString(b.task) || !TASK_ID_RE.test(b.task) || !isString(b.note)) return null;
  return { ok: true, task: b.task, note: b.note };
}
