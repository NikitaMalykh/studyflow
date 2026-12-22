import {
  PLAN_TEXTS, PRIORITY_TEXTS, REASON_PARTS, REASON_TEXTS, REASON_UNKNOWN, TASK_DONE_TEXT, TASK_PLAN_TEXTS,
} from './texts.js';

/** Идентификатор планировщика: задача, правило, занятое время. */
export const ID_RE = /^[TRE][1-9][0-9]{0,5}$/;

export const safeId = (value) => (typeof value === 'string' && ID_RE.test(value) ? value : null);

const isObject = (v) => v !== null && typeof v === 'object' && !Array.isArray(v);
const str = (v, max = 300) => (typeof v === 'string' ? v.trim().slice(0, max) : '');
const num = (v) => (typeof v === 'number' && Number.isFinite(v) ? v : null);
const MAX_SESSIONS = 1000; // сессий на экране; сервер отдаёт заведомо меньше (две недели назад и две вперёд)
const MAX_NAMES = 5; // названий задач в тексте причины

// числа и длительности

/** «3 ч 20 мин», «45 мин», «2 ч». Пустая строка, если число не подходит. */
export function formatDuration(minutes) {
  if (!Number.isFinite(minutes) || minutes < 0) return '';
  const total = Math.round(minutes);
  const h = Math.floor(total / 60);
  const m = total % 60;
  if (h === 0) return `${m} мин`;
  return m === 0 ? `${h} ч` : `${h} ч ${m} мин`;
}

/** Склонение: plural(5, 'балл', 'балла', 'баллов'). Дробное число — родительный единственного («7,5 балла»). */
export function plural(n, one, few, many) {
  if (!Number.isInteger(n)) return few;
  const mod100 = Math.abs(n) % 100;
  const mod10 = mod100 % 10;
  if (mod100 > 10 && mod100 < 20) return many;
  if (mod10 === 1) return one;
  if (mod10 >= 2 && mod10 <= 4) return few;
  return many;
}

/** Баллы задачи (число не более чем с двумя знаками): «10 баллов», «7,5 балла». */
export function formatTaskPoints(points) {
  if (!Number.isFinite(points)) return '';
  const rounded = Math.round(points * 100) / 100;
  const text = String(rounded).replace('.', ',');
  return `${text} ${plural(rounded, 'балл', 'балла', 'баллов')}`;
}

/** Ожидаемые баллы расписания: строка из двух знаков («55.50») → «55,50»; всё остальное не показывается. */
export function formatSchedulePoints(points) {
  return typeof points === 'string' && /^-?\d{1,9}(\.\d{1,2})?$/.test(points) ? points.replace('.', ',') : '';
}

// часовой пояс плана

const zoneWorks = (zone) => {
  try {
    new Intl.DateTimeFormat('ru-RU', { timeZone: zone });
    return true;
  } catch {
    return false; // RangeError: имя, которого Intl не знает
  }
};

/** Пояс браузера (запасной вариант показа). */
export function browserZone() {
  try {
    return new Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';
  } catch {
    return 'UTC';
  }
}

/**
 * Пояс, в котором показывается время: пояс плана; если Intl его не знает (RangeError), — пояс браузера
 * с пометкой (fallback: true), а если и он не годится, — UTC (поправки A8 и A12).
 */
export function resolveZone(planZone, fallbackZone = browserZone()) {
  if (typeof planZone === 'string' && planZone && zoneWorks(planZone)) return { zone: planZone, fallback: false };
  if (typeof fallbackZone === 'string' && fallbackZone && zoneWorks(fallbackZone)) return { zone: fallbackZone, fallback: true };
  return { zone: 'UTC', fallback: true };
}

const capitalize = (s) => (s ? s[0].toUpperCase() + s.slice(1) : s);

/** Форматирование моментов в поясе `zone`: ключ дня ГГГГ-ММ-ДД, время ЧЧ:ММ, заголовок дня, «дата и время». */
export function makeFormatters(zone) {
  const keyFmt = new Intl.DateTimeFormat('en-CA', { timeZone: zone, year: 'numeric', month: '2-digit', day: '2-digit' });
  const timeFmt = new Intl.DateTimeFormat('ru-RU', { timeZone: zone, hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
  const dayFmt = new Intl.DateTimeFormat('ru-RU', { timeZone: zone, weekday: 'long', day: 'numeric', month: 'long' });
  const dayKeyFmt = new Intl.DateTimeFormat('ru-RU', { timeZone: 'UTC', weekday: 'long', day: 'numeric', month: 'long' });
  const dateTimeFmt = new Intl.DateTimeFormat('ru-RU', {
    timeZone: zone, day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
  });
  return {
    dateKey(ms) {
      const parts = {};
      for (const p of keyFmt.formatToParts(ms)) parts[p.type] = p.value;
      return `${parts.year}-${parts.month}-${parts.day}`;
    },
    time: (ms) => timeFmt.format(ms),
    day: (ms) => capitalize(dayFmt.format(ms)),
    dayOfKey: (key) => capitalize(dayKeyFmt.format(keyMs(key))), // подпись дня по дате ГГГГ-ММ-ДД
    dateTime: (ms) => dateTimeFmt.format(ms),
  };
}

/**
 * «Сейчас» для сравнения с сессиями: Plan.now плюс время, прошедшее с получения ответа (поправка gateway-protocol/A9):
 * часы машины могут показывать другое время, а прошедшее с получения плана добавляется к серверным часам.
 */
export function nowMsOf(plan, receivedAt, clockNow) {
  const base = Date.parse(plan?.now);
  if (!Number.isFinite(base)) return clockNow;
  return base + (Number.isFinite(receivedAt) ? Math.max(0, clockNow - receivedAt) : 0);
}

// индексы: задачи и правила

/** Задачи плана по идентификатору. Объекты с неверным идентификатором и повторы не попадают в индекс. */
export function indexTasks(plan) {
  const map = new Map();
  for (const t of Array.isArray(plan?.tasks) ? plan.tasks : []) {
    if (!isObject(t)) continue;
    const id = safeId(t.id);
    if (!id || map.has(id)) continue;
    map.set(id, {
      id,
      title: str(t.title, 200) || id,
      course: str(t.course, 120),
      durationMin: num(t.duration_min),
      doneMin: num(t.done_min),
      deadline: typeof t.deadline === 'string' ? Date.parse(t.deadline) : Number.NaN,
      points: num(t.points),
      priority: typeof t.priority === 'string' ? t.priority : 'normal',
      done: t.status === 'done',
      planState: typeof t.plan === 'string' ? t.plan : 'none',
    });
  }
  return map;
}

/** Правила плана: идентификатор → текст (его строит сервер). */
export function indexRules(plan) {
  const map = new Map();
  for (const r of Array.isArray(plan?.rules) ? plan.rules : []) {
    if (!isObject(r)) continue;
    const id = safeId(r.id);
    const text = str(r.text, 300);
    if (id && text && !map.has(id)) map.set(id, text);
  }
  return map;
}

// расписание по дням

export const PLAN_PAST_DAYS = 14; // столько прошедших суток показывается (сервер хранит столько же)
export const PLAN_AHEAD_DAYS = 14; // окно планирования: сегодня и ещё 13 суток

const DAY_MS = 86_400_000;
const DATE_RE = /^\d{4}-\d{2}-\d{2}$/;
const TIME_RE = /^([01]\d|2[0-4]):[0-5]\d$/;
const keyMs = (key) => Date.parse(`${key}T00:00:00Z`); // даты считаются как календарные, без пояса
const shiftKey = (key, days) => new Date(keyMs(key) + days * DAY_MS).toISOString().slice(0, 10);
const weekdayOf = (key) => ((new Date(keyMs(key)).getUTCDay() + 6) % 7) + 1; // ISO: 1 — понедельник
const dateOrNull = (v) => (typeof v === 'string' && DATE_RE.test(v) ? v : null);

/** Занятое время плана: еженедельное (weekdays, с границами действия) либо разовое (date). */
export function indexEvents(plan) {
  const out = [];
  const seen = new Set();
  for (const e of Array.isArray(plan?.events) ? plan.events : []) {
    if (!isObject(e)) continue;
    const id = safeId(e.id);
    if (!id || seen.has(id) || !TIME_RE.test(e.time_from) || !TIME_RE.test(e.time_to)) continue;
    const weekdays = Array.isArray(e.weekdays) ? new Set(e.weekdays.filter((d) => Number.isInteger(d) && d >= 1 && d <= 7)) : null;
    const date = dateOrNull(e.date);
    if (!date && !(weekdays && weekdays.size)) continue;
    seen.add(id);
    out.push({
      id, title: str(e.title, 200) || id, weekdays, date, from: e.time_from, to: e.time_to,
      validFrom: dateOrNull(e.valid_from), validTo: dateOrNull(e.valid_to),
      skip: new Set(Array.isArray(e.skip_dates) ? e.skip_dates.filter((d) => typeof d === 'string' && DATE_RE.test(d)) : []),
      priority: Number.isInteger(e.priority) && e.priority >= 0 && e.priority <= 20 ? e.priority : 20,
    });
  }
  return out;
}

const eventOn = (event, key) => (event.date
  ? event.date === key
  : event.weekdays.has(weekdayOf(key)) && !event.skip.has(key) && (!event.validFrom || key >= event.validFrom) && (!event.validTo || key <= event.validTo));

/** Сессии существующих задач с ключом дня начала в часовом поясе плана. */
export function* scheduledSessions(plan, { fmt, nowMs, tasks = indexTasks(plan), firstKey = '' }) {
  const items = Array.isArray(plan?.schedule?.items) ? plan.schedule.items : [];
  let shown = 0;
  for (const item of items) {
    if (shown >= MAX_SESSIONS) break;
    if (!isObject(item)) continue;
    const id = safeId(item.task);
    const task = id ? tasks.get(id) : undefined;
    if (!task) continue;
    const start = Date.parse(item.start);
    const end = Date.parse(item.end);
    if (!Number.isFinite(start) || !Number.isFinite(end) || end <= start) continue;
    const key = fmt.dateKey(start);
    if (key < firstKey) continue;
    let endText = fmt.time(end);
    if (endText === '00:00' && fmt.dateKey(end) !== key) endText = '24:00'; // сессия до местной полуночи
    yield { key, entry: {
      kind: 'session', id, title: task.title, course: task.course, start, end,
      startText: fmt.time(start), endText, minutes: Math.round((end - start) / 60_000), past: end < nowMs,
    } };
    shown += 1;
  }
}

/** Группируем сессии и повторяющиеся события по местным дням плана. В устаревшем расписании пропускаем сессии удалённых задач. */
export function scheduleDays(plan, { zone, nowMs, tasks = indexTasks(plan) }) {
  const fmt = makeFormatters(zone);
  const todayKey = fmt.dateKey(nowMs);
  const nowTime = fmt.time(nowMs);
  const firstKey = shiftKey(todayKey, -PLAN_PAST_DAYS);
  let lastKey = shiftKey(todayKey, PLAN_AHEAD_DAYS - 1);
  const byDay = new Map();
  const dayOf = (key) => {
    let day = byDay.get(key);
    if (!day) {
      day = { key, label: fmt.dayOfKey(key), today: key === todayKey, past: key < todayKey, entries: [] };
      byDay.set(key, day);
    }
    return day;
  };
  for (const { key, entry } of scheduledSessions(plan, { fmt, nowMs, tasks, firstKey })) {
    if (key > lastKey) lastKey = key;
    dayOf(key).entries.push(entry);
  }
  const events = indexEvents(plan);
  for (let key = firstKey; events.length && key <= lastKey; key = shiftKey(key, 1)) {
    const seen = new Map(); // одно событие, добавленное дважды (приоритет повышен на период), — одна строка с большим приоритетом
    for (const event of events) {
      if (!eventOn(event, key)) continue;
      const same = `${event.from}|${event.to}|${event.title.toLowerCase()}`;
      const shown = seen.get(same);
      if (shown) {
        if (event.priority > shown.priority) Object.assign(shown, { id: event.id, priority: event.priority });
        continue;
      }
      const entry = {
        kind: 'event', id: event.id, title: event.title, startText: event.from, endText: event.to, priority: event.priority,
        past: key < todayKey || (key === todayKey && event.to <= nowTime),
      };
      seen.set(same, entry);
      dayOf(key).entries.push(entry);
    }
  }
  const days = [...byDay.values()].sort((a, b) => (a.key < b.key ? -1 : a.key > b.key ? 1 : 0));
  for (const day of days) {
    day.entries.sort((a, b) => (a.startText < b.startText ? -1 : a.startText > b.startText ? 1 : 0));
    const sessions = day.entries.filter((e) => e.kind === 'session');
    for (const e of day.entries) { // занятое время, поверх которого стоит сессия, пропускается (время — «ЧЧ:ММ», сравнимо строкой)
      if (e.kind === 'event') e.skipped = sessions.some((s) => s.startText < e.endText && s.endText > e.startText);
    }
  }
  return days;
}

// «Не поместились»

const quote = (title) => `«${title}»`;

function taskNames(ids, tasks) {
  const names = (Array.isArray(ids) ? ids : [])
    .map(safeId)
    .map((id) => (id ? tasks.get(id) : undefined))
    .filter(Boolean)
    .map((t) => quote(t.title));
  if (names.length === 0) return '';
  return names.length > MAX_NAMES ? `${names.slice(0, MAX_NAMES).join(', ')} и др.` : names.join(', ');
}

function ruleNames(ids, rules) {
  const names = (Array.isArray(ids) ? ids : [])
    .map(safeId)
    .map((id) => (id ? rules.get(id) : undefined))
    .filter(Boolean)
    .map(quote);
  if (names.length === 0) return '';
  return names.length > MAX_NAMES ? `${names.slice(0, MAX_NAMES).join(', ')} и др.` : names.join(', ');
}

/**
 * Текст причины, по которой задача не поместилась (Schedule.unscheduled[]).
 * Незнакомая причина — общий текст (протокол может вырасти раньше клиента). Недостающие поля пропускаются.
 */
export function reasonText(entry, { tasks, rules }) {
  const reason = typeof entry?.reason === 'string' ? entry.reason : '';
  if (!Object.hasOwn(REASON_TEXTS, reason)) return REASON_UNKNOWN;
  const base = REASON_TEXTS[reason];
  const dur = (v) => formatDuration(num(v));
  const join = (parts) => (parts.length ? `${base}: ${parts.join(', ')}.` : `${base}.`);
  switch (reason) {
    case 'dependency': {
      const list = taskNames(entry.tasks, tasks);
      return list ? `${base}: ${list}.` : `${base}.`;
    }
    case 'pin_unavailable':
    case 'rules_conflict': {
      const list = ruleNames(entry.rules, rules);
      return list ? `${base}: ${list}.` : `${base}.`;
    }
    case 'too_long_for_window':
      return join([
        ...(dur(entry.need_min) ? [`задача ${dur(entry.need_min)}`] : []),
        ...(dur(entry.longest_min) ? [`${REASON_PARTS.longest} ${dur(entry.longest_min)}`] : []),
      ]);
    case 'session_limits':
      return join([
        ...(dur(entry.need_min) ? [`${REASON_PARTS.need} ${dur(entry.need_min)}`] : []),
        ...(dur(entry.free_min) ? [`${REASON_PARTS.gather} ${dur(entry.free_min)}`] : []),
      ]);
    case 'chain_no_time': {
      const head = join([
        ...(dur(entry.need_min) ? [`${REASON_PARTS.need} ${dur(entry.need_min)}`] : []),
        ...(dur(entry.free_min) ? [`${REASON_PARTS.free} ${dur(entry.free_min)}`] : []),
      ]);
      const list = taskNames(entry.tasks, tasks);
      return list ? `${head} ${REASON_PARTS.chain}: ${list}.` : head;
    }
    case 'no_time_before_deadline':
      return join([
        ...(dur(entry.need_min) ? [`${REASON_PARTS.need} ${dur(entry.need_min)}`] : []),
        ...(dur(entry.free_min) ? [`${REASON_PARTS.free} ${dur(entry.free_min)}`] : []),
      ]);
    case 'no_capacity': {
      const head = join([
        ...(dur(entry.need_min) ? [`${REASON_PARTS.need} ${dur(entry.need_min)}`] : []),
        ...(dur(entry.free_min) ? [`${REASON_PARTS.free} ${dur(entry.free_min)}`] : []),
        ...(dur(entry.demand_min) ? [`${REASON_PARTS.demand} ${dur(entry.demand_min)}`] : []),
      ]);
      const list = taskNames(entry.tasks, tasks);
      return list ? `${head} ${REASON_PARTS.tasks}: ${list}.` : head;
    }
    default:
      return `${base}.`; // deadline_passed
  }
}

/** Невместившиеся задачи: { id, title, text }. Задачи, которых нет в списке, пропускаются. */
export function unscheduledList(plan, { tasks = indexTasks(plan), rules = indexRules(plan) } = {}) {
  const out = [];
  for (const entry of Array.isArray(plan?.schedule?.unscheduled) ? plan.schedule.unscheduled : []) {
    if (!isObject(entry)) continue;
    const id = safeId(entry.task);
    const task = id ? tasks.get(id) : undefined;
    if (!task) continue;
    out.push({ id, title: task.title, text: reasonText(entry, { tasks, rules }) });
  }
  return out;
}

/** Нарушенные мягкие правила: { id, text, amount }. amount (минуты сверх нормы) есть не у всех правил. */
export function violationList(plan, { rules = indexRules(plan) } = {}) {
  const out = [];
  for (const entry of Array.isArray(plan?.schedule?.soft_violations) ? plan.schedule.soft_violations : []) {
    if (!isObject(entry)) continue;
    const id = safeId(entry.rule);
    const text = id ? rules.get(id) : undefined;
    if (!text) continue;
    out.push({ id, text, amount: formatDuration(num(entry.amount_min)) });
  }
  return out;
}

// задачи

/** Строки списка задач: сначала активные, затем выполненные (порядок сервера внутри групп). */
export function taskRows(plan, { zone, tasks = indexTasks(plan) }) {
  const fmt = makeFormatters(zone);
  const lateBy = new Map();
  for (const entry of Array.isArray(plan?.schedule?.late) ? plan.schedule.late : []) {
    const id = isObject(entry) ? safeId(entry.task) : null;
    const minutes = isObject(entry) ? num(entry.late_min) : null;
    if (id && minutes !== null) lateBy.set(id, minutes);
  }
  const rows = [];
  for (const t of tasks.values()) {
    const meta = [];
    if (t.course) meta.push(t.course);
    if (!t.done && t.durationMin !== null) {
      const left = formatDuration(Math.max(0, t.durationMin - (t.doneMin ?? 0)));
      if (left) meta.push(`${PLAN_TEXTS.left} ${left}`);
    }
    if (Number.isFinite(t.deadline)) meta.push(`${PLAN_TEXTS.deadline}: ${fmt.dateTime(t.deadline)}`);
    const points = formatTaskPoints(t.points);
    if (points) meta.push(points);
    const priority = Object.hasOwn(PRIORITY_TEXTS, t.priority) ? PRIORITY_TEXTS[t.priority] : '';
    if (priority) meta.push(priority);

    let status = '';
    if (t.done) {
      status = TASK_DONE_TEXT;
    } else if (Object.hasOwn(TASK_PLAN_TEXTS, t.planState)) {
      status = TASK_PLAN_TEXTS[t.planState];
      if (t.planState === 'late' && lateBy.has(t.id)) {
        const late = formatDuration(lateBy.get(t.id));
        if (late) status = `${status} ${PLAN_TEXTS.by} ${late}`;
      }
    }
    rows.push({ id: t.id, title: t.title, meta, status, planState: t.planState, done: t.done });
  }
  return [...rows.filter((r) => !r.done), ...rows.filter((r) => r.done)];
}

// модель панели

/**
 * Всё, что показывает панель, одним объектом (без DOM).
 *   status: null | 'loading' | 'failed' (плана нет, повторяем) | 'failed_retry' (кнопка) | 'update_failed' (план есть, обновить не удалось).
 */
export function buildPlanView(state, { nowClock = Date.now(), browserZoneName } = {}) {
  const plan = isObject(state?.plan) ? state.plan : null;
  let status = null;
  if (plan === null) {
    if (state?.planError) status = state.planLoading ? 'failed' : 'failed_retry';
    else if (state?.planLoading) status = 'loading';
  } else if (state?.planError && !state.planLoading) {
    status = 'update_failed';
  }
  if (plan === null) return { status, hasPlan: false };

  const { zone, fallback } = resolveZone(plan.timezone, browserZoneName);
  const nowMs = nowMsOf(plan, state.planReceivedAt, nowClock);
  const zoneOffset = new Intl.DateTimeFormat('en-US', { timeZone: zone, timeZoneName: 'shortOffset' })
    .formatToParts(nowMs).find((part) => part.type === 'timeZoneName')?.value;
  const tasks = indexTasks(plan);
  const rules = indexRules(plan);
  const schedule = isObject(plan.schedule) ? plan.schedule : null;
  return {
    status,
    hasPlan: true,
    zone,
    zoneOffset,
    zoneFallback: fallback,
    stale: schedule?.stale === true,
    hasSchedule: schedule !== null,
    ...splitDays(scheduleDays(plan, { zone, nowMs, tasks })),
    unscheduled: unscheduledList(plan, { tasks, rules }),
    violations: violationList(plan, { rules }),
    points: schedule ? formatSchedulePoints(schedule.points) : '',
    tasks: taskRows(plan, { zone, tasks }),
  };
}

/** Подпись занятого времени: «занято», приоритет ниже 20 и пометка о пропуске. */
const eventNote = (e) => [
  e.skipped ? PLAN_TEXTS.skipped : PLAN_TEXTS.busy,
  `${PLAN_TEXTS.busyPriority} ${e.priority}`,
].filter(Boolean).join(' · ');

const splitDays = (all) => ({ days: all.filter((d) => !d.past), pastDays: all.filter((d) => d.past) });

// отрисовка

/** Документ передаётся извне. Пользовательский текст выводим без разбора HTML. */
export class PlanPanel {
  constructor({ root, doc = globalThis.document, clock = () => Date.now(), onRetry = () => {}, onAddFirstTask, onTaskNote, browserZoneName } = {}) {
    Object.assign(this, { root, doc, clock, onRetry, onAddFirstTask, onTaskNote, browserZoneName });
    this.sig = null;
    this.addTaskHintVisible = false;
  }

  el(tag, className, text) {
    const node = this.doc.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  addTaskNoteButton(row, task) {
    if (!this.onTaskNote) return;
    row.className += ' plan-task-with-note';
    const button = this.el('button', 'task-note-button', '+');
    button.type = 'button';
    button.title = 'Примечание к задаче';
    button.setAttribute('aria-label', `Примечание к задаче «${task.title}»`);
    button.setAttribute('aria-haspopup', 'dialog');
    button.addEventListener('click', () => this.onTaskNote(task.id, task.title));
    row.append(button);
  }

  /** Перерисовать, если изменилось то, от чего зависит вид (или прошла минута: «прошедшие» сессии). */
  render(state, { force = false } = {}) {
    const minute = Math.floor(this.clock() / 60_000);
    const sig = [state.plan, state.planLoading, state.planError, state.planReceivedAt, state.planEnabled, minute];
    if (!force && this.sig && sig.every((v, i) => v === this.sig[i])) return false;
    this.sig = sig;
    let nodes;
    try {
      nodes = this.build(buildPlanView(state, { nowClock: this.clock(), browserZoneName: this.browserZoneName }));
    } catch (err) {
      // Кривые данные не должны оставлять панель пустой без объяснения.
      console.error('Не удалось показать план', err);
      nodes = [this.el('p', 'plan-note plan-note-error', PLAN_TEXTS.loadFailed)];
    }
    this.root.replaceChildren(...nodes);
    return true;
  }

  build(view) {
    const nodes = [];
    const note = (text, cls = '') => nodes.push(this.el('p', `plan-note ${cls}`.trim(), text));
    const retry = () => {
      const button = this.el('button', 'plan-retry', PLAN_TEXTS.retry);
      button.type = 'button';
      button.addEventListener('click', () => this.onRetry());
      nodes.push(button);
    };

    if (view.status === 'loading') note(PLAN_TEXTS.loading);
    if (view.status === 'failed') note(`${PLAN_TEXTS.loadFailed}. ${PLAN_TEXTS.retrying}`, 'plan-note-error');
    if (view.status === 'failed_retry') {
      note(PLAN_TEXTS.loadFailed, 'plan-note-error');
      retry();
    }
    if (view.status === 'update_failed') {
      note(PLAN_TEXTS.updateFailed, 'plan-note-error');
      retry();
    }
    if (!view.hasPlan) return nodes;

    if (view.stale) note(`${PLAN_TEXTS.stale}.`, 'plan-note-stale');
    if (view.zoneFallback) note(`${PLAN_TEXTS.zoneFallback}.`);

    // Расписание
    const schedule = this.el('section', 'plan-section plan-schedule');
    const scheduleHeading = [PLAN_TEXTS.scheduleTitle, view.zone, view.zoneOffset].filter(Boolean).join(' · ');
    schedule.append(this.el('h3', 'plan-heading', scheduleHeading));
    if (view.pastDays.length) {
      const past = this.el('details', 'plan-past');
      past.append(this.el('summary', 'plan-past-title', PLAN_TEXTS.pastTitle));
      for (const day of view.pastDays) past.append(this.buildDay(day));
      schedule.append(past);
    }
    if (view.days.length === 0) schedule.append(this.el('p', 'plan-empty', view.hasSchedule ? PLAN_TEXTS.noSessions : PLAN_TEXTS.noSchedule));
    for (const day of view.days) schedule.append(this.buildDay(day));
    if (view.points) schedule.append(this.el('p', 'plan-points', `${PLAN_TEXTS.points}: ${view.points}`));
    nodes.push(schedule);

    // Не поместились
    if (view.unscheduled.length) {
      const section = this.el('section', 'plan-section plan-unscheduled');
      section.append(this.el('h3', 'plan-heading', PLAN_TEXTS.unscheduledTitle));
      const list = this.el('ul', 'plan-list');
      for (const item of view.unscheduled) {
        const li = this.el('li', 'plan-unscheduled-item');
        li.dataset.task = item.id; // id проверен по ID_RE (safeId)
        li.append(this.el('span', 'plan-item-title', item.title), this.el('span', 'plan-item-text', item.text));
        this.addTaskNoteButton(li, item);
        list.append(li);
      }
      section.append(list);
      nodes.push(section);
    }

    // Нарушенные пожелания
    if (view.violations.length) {
      const section = this.el('section', 'plan-section plan-violations');
      section.append(this.el('h3', 'plan-heading', PLAN_TEXTS.violationsTitle));
      const list = this.el('ul', 'plan-list');
      for (const v of view.violations) {
        const li = this.el('li', 'plan-violation', v.amount ? `${v.text} — ${PLAN_TEXTS.by} ${v.amount}` : v.text);
        li.dataset.rule = v.id;
        list.append(li);
      }
      section.append(list);
      nodes.push(section);
    }

    // Задачи
    const tasks = this.el('section', 'plan-section plan-tasks');
    tasks.append(this.el('h3', 'plan-heading', PLAN_TEXTS.tasksTitle));
    if (view.tasks.length === 0) {
      tasks.append(this.el('p', 'plan-empty', PLAN_TEXTS.noTasks));
      if (this.onAddFirstTask) {
        const button = this.el('button', 'plan-add-task', PLAN_TEXTS.addFirstTask);
        const hint = this.el('p', 'plan-add-task-hint', this.addTaskHintVisible ? PLAN_TEXTS.addTaskHint : '');
        hint.setAttribute('role', 'status');
        button.type = 'button';
        button.addEventListener('click', () => {
          if (!this.addTaskHintVisible) {
            this.addTaskHintVisible = true;
            hint.textContent = PLAN_TEXTS.addTaskHint;
          }
          this.onAddFirstTask();
        });
        tasks.append(button, hint);
      }
      nodes.push(tasks);
      return nodes;
    }
    this.addTaskHintVisible = false;
    const list = this.el('ul', 'plan-list');
    for (const row of view.tasks) {
      const kind = row.done ? 'done' : Object.hasOwn(TASK_PLAN_TEXTS, row.planState) ? row.planState : 'none';
      const li = this.el('li', `plan-task plan-task-${kind}`);
      li.dataset.task = row.id;
      li.append(this.el('span', 'plan-item-title', row.title));
      if (row.status) li.append(this.el('span', 'plan-task-status', row.status));
      if (row.meta.length) li.append(this.el('span', 'plan-item-text', row.meta.join(' · ')));
      this.addTaskNoteButton(li, row);
      list.append(li);
    }
    tasks.append(list);
    nodes.push(tasks);
    return nodes;
  }

  buildDay(day) {
    const box = this.el('div', day.today ? 'plan-day plan-day-today' : 'plan-day');
    box.dataset.day = day.key; // ГГГГ-ММ-ДД, сформирован клиентом из числовых частей даты
    box.append(
      this.el('h4', 'plan-day-title', day.today ? `${day.label} (${PLAN_TEXTS.today})` : day.label),
      this.buildDayList(day.entries),
    );
    return box;
  }

  buildDayList(entries) {
    const list = this.el('ul', 'plan-list plan-sessions');
    for (const s of entries) {
      const busy = s.kind === 'event';
      const li = this.el('li', ['plan-session', busy && `plan-event plan-prio-${s.priority}`, busy && s.skipped && 'plan-event-skipped', s.past && 'plan-session-past'].filter(Boolean).join(' '));
      if (busy) li.dataset.event = s.id; // id проверен по ID_RE (safeId)
      else li.dataset.task = s.id;
      li.append(
        this.el('span', 'plan-time', `${s.startText}–${s.endText}`),
        this.el('span', 'plan-item-title', s.title),
        this.el('span', 'plan-item-text', busy ? eventNote(s) : [s.course, formatDuration(s.minutes)].filter(Boolean).join(' · ')),
      );
      if (!busy) this.addTaskNoteButton(li, s);
      list.append(li);
    }
    return list;
  }
}
