const SAVE_DELAY_MS = 800;

export class TaskNoteEditor {
  constructor({ dialog, taskName, input, putTaskNote, onError = () => {} }) {
    Object.assign(this, { dialog, taskName, input, putTaskNote, onError });
    this.notes = new Map(); // сохранённое на сервере: id → текст
    this.unsaved = new Map(); // правки, которые сервер ещё не подтвердил: id → текст
    this.inFlight = new Set();
    this.confirmed = new Map(); // сохранено этой вкладкой, а план этого ещё не показал: id → текст или null
    this.timers = new Map();
    this.plan = null;
    this.generation = 0; // ответы, пришедшие после clear(), не трогают состояние
    this.activeTask = null;
    input.addEventListener('input', () => {
      if (this.activeTask === null) return;
      this.unsaved.set(this.activeTask, this.input.value);
      this.schedule(this.activeTask);
    });
    dialog.addEventListener('close', () => {
      if (dialog.open) return;
      if (this.activeTask !== null) this.flush(this.activeTask);
      this.activeTask = null;
      this.input.value = '';
    });
  }

  /**
   * Примечания из плана; задачи с несохранённой или отправляемой правкой не трогаем.
   * План, запрошенный до конца сохранения, несёт старое примечание, а ревизия от примечаний не растёт:
   * подтверждённое сервером значение держим, пока план его не покажет.
   */
  syncFromPlan(plan) {
    if (plan === this.plan) return;
    this.plan = plan;
    const notes = new Map();
    for (const task of plan?.tasks ?? []) {
      const note = typeof task.note === 'string' ? task.note : null;
      if (this.confirmed.has(task.id) && this.confirmed.get(task.id) === note) this.confirmed.delete(task.id);
      if (this.unsaved.has(task.id) || this.inFlight.has(task.id) || this.confirmed.has(task.id)) {
        if (this.notes.has(task.id)) notes.set(task.id, this.notes.get(task.id));
      } else if (note !== null) {
        notes.set(task.id, task.note);
      }
    }
    this.notes = notes;
  }

  value(id) {
    return this.unsaved.has(id) ? this.unsaved.get(id) : (this.notes.get(id) ?? '');
  }

  open(id, title) {
    this.activeTask = id;
    this.taskName.textContent = title;
    this.input.value = this.value(id);
    this.dialog.showModal();
  }

  schedule(id) {
    clearTimeout(this.timers.get(id));
    this.timers.set(id, setTimeout(() => this.flush(id), SAVE_DELAY_MS));
  }

  /** По одному запросу на задачу; текст, изменившийся за время запроса, уходит следующим. */
  async flush(id) {
    clearTimeout(this.timers.get(id));
    this.timers.delete(id);
    if (this.inFlight.has(id) || !this.unsaved.has(id)) return;
    const text = this.unsaved.get(id);
    const generation = this.generation;
    this.inFlight.add(id);
    let failed = false;
    try {
      await this.putTaskNote(id, text);
    } catch (err) {
      failed = true;
      if (generation === this.generation) this.onError(err?.code);
    }
    if (generation !== this.generation) return;
    this.inFlight.delete(id);
    if (!failed) {
      if (text.trim()) this.notes.set(id, text);
      else this.notes.delete(id);
      this.confirmed.set(id, text.trim() ? text : null);
      if (this.unsaved.get(id) === text) this.unsaved.delete(id);
    }
    // После ошибки повторяем только новый текст: тот же ушёл бы снова со следующей правкой или закрытием окна.
    if (this.unsaved.has(id) && this.unsaved.get(id) !== text) this.flush(id);
  }

  clear() {
    this.generation += 1;
    for (const timer of this.timers.values()) clearTimeout(timer);
    this.timers.clear();
    this.notes.clear();
    this.confirmed.clear();
    this.unsaved.clear();
    this.inFlight.clear();
    this.plan = null;
    this.activeTask = null;
    this.input.value = '';
    this.taskName.textContent = '';
    if (this.dialog.open) this.dialog.close();
  }
}
