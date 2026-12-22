import { CONFIRM_EXPIRED, CONFIRM_LEFT, confirmTexts } from './texts.js';

export class ConfirmCard {
  /**
   * root — контейнер плашки; doc — документ (в тестах фейковый); onAnswer(confirm, accept) — нажата кнопка.
   * tick/untick — периодический таймер для обратного отсчёта (setInterval/clearInterval, в тестах поддельные).
   */
  constructor({
    root, doc = globalThis.document, onAnswer = () => {}, clock = () => Date.now(),
    tick = (fn, ms) => setInterval(fn, ms), untick = (id) => clearInterval(id),
  } = {}) {
    Object.assign(this, { root, doc, onAnswer, clock, tick, untick });
    this.current = null;
    this.timerId = null;

    const el = (tag, className) => {
      const node = doc.createElement(tag);
      node.className = className;
      return node;
    };
    this.title = el('p', 'confirm-title');
    this.list = el('ul', 'confirm-items');
    this.left = el('p', 'confirm-left');
    this.accept = el('button', 'confirm-btn confirm-accept');
    this.decline = el('button', 'confirm-btn confirm-decline');
    this.accept.type = 'button';
    this.decline.type = 'button';
    this.accept.addEventListener('click', () => this.answer(true));
    this.decline.addEventListener('click', () => this.answer(false));
    const actions = el('div', 'confirm-actions');
    actions.append(this.decline, this.accept);
    root.replaceChildren(this.title, this.list, this.left, actions);
    root.hidden = true;
  }

  answer(accept) {
    const c = this.current;
    if (c && !c.sending) this.onAnswer(c, accept);
  }

  /** Показать плашку для confirm (объект из состояния) или скрыть (null). Повторный вызов с тем же объектом ничего не делает. */
  render(confirm) {
    if (confirm === this.current) return;
    this.current = confirm;
    if (!confirm) {
      this.stopTimer();
      this.root.hidden = true;
      return;
    }
    const texts = confirmTexts(confirm.kind);
    this.title.textContent = texts.title;
    this.accept.textContent = texts.accept;
    this.decline.textContent = texts.decline;
    this.list.replaceChildren(
      ...confirm.items.map((item) => {
        const li = this.doc.createElement('li');
        li.className = 'confirm-item';
        li.textContent = item.title || item.id; // название — только как текст
        return li;
      }),
    );
    this.accept.disabled = confirm.sending;
    this.decline.disabled = confirm.sending;
    this.root.hidden = false;
    this.updateLeft();
    this.stopTimer();
    if (Number.isFinite(confirm.expiresAt)) this.timerId = this.tick(() => this.updateLeft(), 1000);
  }

  /** «Осталось N с» до автоматического отказа; сервер сам закроет запрос (confirm_end с expired). */
  updateLeft() {
    const c = this.current;
    if (!c || !Number.isFinite(c.expiresAt)) {
      this.left.textContent = '';
      return;
    }
    const seconds = Math.max(0, Math.ceil((c.expiresAt - this.clock()) / 1000));
    this.left.textContent = seconds > 0 ? `${CONFIRM_LEFT} ${seconds} с` : CONFIRM_EXPIRED;
  }

  stopTimer() {
    if (this.timerId !== null) this.untick(this.timerId);
    this.timerId = null;
  }
}
