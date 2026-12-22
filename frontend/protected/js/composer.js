const DRAFT_KEY = 'studyflow.draft';
const DRAFT_DELAY_MS = 300;

const codePoints = (s) => [...s].length;

export class Composer {
  constructor({ form, input, attachBtn, fileInput, sendBtn, attachmentsEl, getLimits, onSubmit, onStop, onNotice }) {
    Object.assign(this, { form, input, attachBtn, fileInput, sendBtn, attachmentsEl, getLimits, onSubmit, onStop, onNotice });
    this.mode = 'send';
    this.chips = []; // { file, url }
    this.pending = new Map(); // clientMsgId -> { text, chips }
    this.draftTimer = null;

    this.input.value = this.loadDraft();
    this.autosize();

    this.input.addEventListener('input', () => {
      this.autosize();
      this.scheduleDraft();
    });
    this.input.addEventListener('keydown', (e) => this.onKeydown(e));
    this.input.addEventListener('paste', (e) => this.onPaste(e));
    this.attachBtn.addEventListener('click', () => this.fileInput.click());
    this.fileInput.addEventListener('change', () => {
      this.addFiles([...this.fileInput.files]);
      this.fileInput.value = ''; // тот же файл можно выбрать повторно
    });
    this.form.addEventListener('submit', (e) => {
      e.preventDefault();
      if (this.mode === 'stop') this.onStop();
      else this.onSubmit();
    });
    window.addEventListener('pagehide', () => this.saveDraft());
  }

  // клавиатура

  onKeydown(e) {
    if (e.key !== 'Enter' || e.isComposing || e.keyCode === 229) return;
    if (window.matchMedia('(pointer: coarse)').matches) return; // телефон: Enter — перенос строки
    if (e.ctrlKey) {
      e.preventDefault();
      this.insertNewline();
      return;
    }
    if (e.shiftKey) return; // браузер вставит перенос сам
    e.preventDefault();
    if (this.mode === 'stop') this.onNotice('turn_in_progress');
    else this.onSubmit();
  }

  insertNewline() {
    this.input.setRangeText('\n', this.input.selectionStart, this.input.selectionEnd, 'end');
    this.input.dispatchEvent(new Event('input', { bubbles: true }));
  }

  autosize() {
    this.input.style.height = 'auto';
    this.input.style.height = `${Math.min(this.input.scrollHeight + 2, Math.round(window.innerHeight * 0.4))}px`;
  }

  // вложения

  onPaste(e) {
    const files = [...(e.clipboardData?.files ?? [])].filter((f) => f.type.startsWith('image/'));
    if (files.length === 0) return;
    e.preventDefault();
    this.addFiles(files);
  }

  addFiles(files) {
    const limits = this.getLimits();
    for (const file of files) {
      if (!file.type.startsWith('image/')) {
        this.onNotice('invalid_image');
        continue;
      }
      if (this.chips.length >= limits.max_images) {
        this.onNotice('too_many_images');
        break;
      }
      if (file.size > limits.max_image_bytes) {
        this.onNotice('payload_too_large');
        continue;
      }
      this.chips.push({ file, url: URL.createObjectURL(file) });
    }
    this.renderChips();
  }

  removeChip(chip) {
    this.chips = this.chips.filter((c) => c !== chip);
    URL.revokeObjectURL(chip.url);
    this.renderChips();
  }

  renderChips() {
    this.attachmentsEl.replaceChildren();
    for (const chip of this.chips) {
      const li = document.createElement('li');
      li.className = 'attachment';
      const img = document.createElement('img');
      img.src = chip.url; // blob: — разрешён в CSP (img-src)
      img.alt = 'Прикреплённое изображение';
      const remove = document.createElement('button');
      remove.type = 'button';
      remove.textContent = '×';
      remove.setAttribute('aria-label', 'Убрать изображение');
      remove.addEventListener('click', () => this.removeChip(chip));
      li.append(img, remove);
      this.attachmentsEl.append(li);
    }
    this.attachmentsEl.hidden = this.chips.length === 0;
  }

  // отправка и возврат

  /**
   * Забрать содержимое для отправки. Поле очищается, содержимое запоминается под clientMsgId.
   * null — отправлять нечего или текст не проходит проверку (причина показана уведомлением).
   */
  take(clientMsgId) {
    const text = this.input.value.replace(/\r\n?/g, '\n').trim();
    const files = this.chips.map((c) => c.file);
    if (!text && files.length === 0) return null;
    if (codePoints(text) > this.getLimits().max_text_chars) {
      this.onNotice('text_too_long');
      return null;
    }
    const entry = { text, chips: this.chips };
    this.pending.set(clientMsgId, entry);
    this.chips = [];
    this.input.value = '';
    this.autosize();
    this.renderChips();
    this.saveDraft();
    return { text, files, previews: entry.chips.map((c) => ({ previewUrl: c.url })) };
  }

  /** Вернуть текст и картинки неудавшейся отправки; то, что пользователь успел набрать, остаётся ниже. */
  restore(clientMsgId) {
    const entry = this.pending.get(clientMsgId);
    if (!entry) return;
    this.pending.delete(clientMsgId);
    const typed = this.input.value;
    this.input.value = typed ? `${entry.text}\n${typed}` : entry.text;
    const room = Math.max(0, this.getLimits().max_images - this.chips.length);
    const keep = entry.chips.slice(0, room);
    for (const chip of entry.chips.slice(room)) URL.revokeObjectURL(chip.url);
    this.chips = [...keep, ...this.chips];
    this.renderChips();
    this.autosize();
    this.saveDraft();
    this.input.focus();
  }

  /** Отправка завершена: локальные файлы и превью больше не нужны. */
  forget(clientMsgId) {
    const entry = this.pending.get(clientMsgId);
    if (!entry) return;
    this.pending.delete(clientMsgId);
    for (const chip of entry.chips) URL.revokeObjectURL(chip.url);
  }

  /** 'send' — кнопка отправляет; 'stop' — идёт ответ, кнопка останавливает. */
  setMode(mode) {
    this.mode = mode;
    this.sendBtn.dataset.mode = mode;
    const label = mode === 'stop' ? 'Остановить ответ' : 'Отправить';
    this.sendBtn.setAttribute('aria-label', label);
    this.sendBtn.title = label;
  }

  focus() {
    this.input.focus();
  }

  // черновик (sessionStorage: переживает перезагрузку и переход на вход)

  loadDraft() {
    try {
      return sessionStorage.getItem(DRAFT_KEY) ?? '';
    } catch {
      return '';
    }
  }

  scheduleDraft() {
    clearTimeout(this.draftTimer);
    this.draftTimer = setTimeout(() => this.saveDraft(), DRAFT_DELAY_MS);
  }

  saveDraft() {
    clearTimeout(this.draftTimer);
    try {
      if (this.input.value) sessionStorage.setItem(DRAFT_KEY, this.input.value);
      else sessionStorage.removeItem(DRAFT_KEY);
    } catch {
      /* хранилище недоступно — черновик не сохраняется */
    }
  }
}
