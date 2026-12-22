import { makeFormatters, nowMsOf, resolveZone, scheduledSessions } from './plan.js';
import { CALENDAR_TEXTS, PLAN_TEXTS } from './texts.js';

const monthFormat = new Intl.DateTimeFormat('ru-RU', { timeZone: 'UTC', month: 'long', year: 'numeric' });
const monthStart = (key) => new Date(`${key}-01T00:00:00Z`);

function moveMonth(key, offset) {
  const date = monthStart(key);
  date.setUTCMonth(date.getUTCMonth() + offset);
  return date.toISOString().slice(0, 7);
}

/** Неделя начинается с понедельника, ячейки перед первым числом пустые. */
export function calendarDays(month) {
  const first = monthStart(month);
  const leading = (first.getUTCDay() + 6) % 7;
  const last = monthStart(moveMonth(month, 1));
  last.setUTCDate(0);
  return [
    ...Array(leading).fill(null),
    ...Array.from({ length: last.getUTCDate() }, (_, i) => i + 1),
  ];
}

export class CalendarPanel {
  constructor({ grid, heading, previous, next, details, status, buildDayList }) {
    Object.assign(this, { grid, heading, details, status, buildDayList });
    this.month = null;
    this.renderedMonth = null;
    this.today = null;
    this.selected = null;
    this.buttons = new Map();
    this.signature = null;

    previous.addEventListener('click', () => this.changeMonth(-1));
    next.addEventListener('click', () => this.changeMonth(1));
  }

  render(state, clockNow = Date.now()) {
    const { plan, planReceivedAt, planLoading, planError } = state;
    const minute = Math.floor(clockNow / 60_000);
    const signature = [plan, planReceivedAt, planLoading, planError, minute];
    if (this.signature && signature.every((value, i) => value === this.signature[i])) return;
    this.signature = signature;

    const { zone } = resolveZone(plan?.timezone);
    this.fmt = makeFormatters(zone);
    const nowMs = nowMsOf(plan, planReceivedAt, clockNow);
    const previousCurrentMonth = this.today?.slice(0, 7);
    this.today = this.fmt.dateKey(nowMs);
    if (!this.month || (!this.selected && this.month === previousCurrentMonth)) {
      this.month = this.today.slice(0, 7);
    }

    this.sessions = new Map();
    for (const { key, entry } of scheduledSessions(plan, { fmt: this.fmt, nowMs })) {
      const entries = this.sessions.get(key) ?? [];
      entries.push(entry);
      this.sessions.set(key, entries);
    }
    this.plan = plan;
    let statusText = '';
    if (planError) statusText = plan ? PLAN_TEXTS.updateFailed : PLAN_TEXTS.loadFailed;
    else if (!plan) statusText = PLAN_TEXTS.loading;
    else if (plan.schedule?.stale) statusText = `${PLAN_TEXTS.stale}.`;
    this.status.classList.toggle('plan-note-error', Boolean(planError));
    this.status.classList.toggle('plan-note-stale', !planError && plan?.schedule?.stale === true);
    this.status.hidden = !statusText;
    if (this.status.textContent !== statusText) this.status.textContent = statusText;
    this.update();
  }

  changeMonth(offset) {
    if (!this.month) return;
    this.month = moveMonth(this.month, offset);
    this.selected = null;
    this.update();
  }

  update() {
    if (this.renderedMonth !== this.month) this.buildMonth();
    for (const [key, button] of this.buttons) {
      const hasTasks = this.sessions.has(key);
      button.classList.toggle('calendar-day-has-tasks', hasTasks);
      button.setAttribute('aria-pressed', String(key === this.selected));
      button.setAttribute('aria-label', hasTasks ? `${this.fmt.dayOfKey(key)}. ${CALENDAR_TEXTS.hasTasks}` : this.fmt.dayOfKey(key));
      if (key === this.today) button.setAttribute('aria-current', 'date');
      else button.removeAttribute('aria-current');
    }
    this.showDay();
  }

  buildMonth() {
    this.renderedMonth = this.month;
    this.heading.textContent = monthFormat.format(monthStart(this.month));
    this.buttons.clear();
    const days = calendarDays(this.month).map((day) => {
      if (day === null) return document.createElement('span');
      const key = `${this.month}-${String(day).padStart(2, '0')}`;
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'calendar-day';
      button.textContent = String(day);
      button.setAttribute('aria-controls', this.details.id);
      button.addEventListener('click', () => {
        this.buttons.get(this.selected)?.setAttribute('aria-pressed', 'false');
        this.selected = key;
        button.setAttribute('aria-pressed', 'true');
        this.showDay();
        this.details.firstElementChild.scrollIntoView({ block: 'nearest' });
      });
      this.buttons.set(key, button);
      return button;
    });
    this.grid.replaceChildren(...days);
  }

  showDay() {
    const note = document.createElement('p');
    note.className = 'plan-empty';
    if (!this.selected) {
      note.textContent = CALENDAR_TEXTS.selectDay;
      this.details.replaceChildren(note);
      return;
    }
    const heading = document.createElement('h3');
    heading.className = 'calendar-details-title';
    heading.textContent = this.fmt.dayOfKey(this.selected);
    const entries = this.sessions.get(this.selected);
    if (entries) {
      entries.sort((a, b) => a.start - b.start);
      this.details.replaceChildren(heading, this.buildDayList(entries));
      return;
    }
    if (this.plan) note.textContent = CALENDAR_TEXTS.noTasks;
    this.details.replaceChildren(heading, ...(this.plan ? [note] : []));
  }
}
