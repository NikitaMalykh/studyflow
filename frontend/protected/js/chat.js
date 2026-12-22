import { activityLabel } from './texts.js';

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;

const STATUS_NOTES = { cancelled: 'Остановлено', length: 'Ответ обрезан по длине' };

/** Адрес картинки: локальное превью (blob:) или вложение сервера по id. null — показывать нечего. */
function imageSrc(image) {
  if (typeof image.previewUrl === 'string' && image.previewUrl.startsWith('blob:')) return image.previewUrl;
  if (typeof image.id === 'string' && UUID_RE.test(image.id)) return `/api/chat/attachments/${image.id}`;
  return null;
}

/**
 * Подпись текущего вызова инструмента: верхний элемент стека state.activity.
 * Пустая строка, если вызовов нет.
 */
export function activityText(state) {
  const top = state.activity?.length ? state.activity[state.activity.length - 1] : null;
  return top ? `${activityLabel(top.tool)}…` : '';
}

/** Состояние → плоский список пузырей в порядке показа. */
export function buildItems(state) {
  const items = [];
  for (const m of state.messages) {
    items.push({ key: `m${m.id}`, role: m.role, text: m.text ?? '', images: m.images ?? [], note: STATUS_NOTES[m.status] ?? '' });
  }
  for (const u of state.unsaved) {
    items.push({ key: u.key, role: u.role, text: u.text, images: u.images ?? [], note: 'Не сохранено', cls: 'unsaved' });
  }
  const live = state.live;
  if (live) {
    const accepted = live.turnId !== null;
    items.push({ key: 'live-user', role: 'user', text: live.userText, images: live.userImages, note: '', cls: accepted ? '' : 'pending' });
    if (accepted) {
      // Пока текста нет, подпись вызова стоит вместо «Ассистент отвечает»; когда текст уже начался (ответ до
      // вызовов и после них), подпись идёт отдельной строкой состояния под ответом.
      const waiting = live.text === '';
      const doing = activityText(state);
      items.push({
        key: 'live-assistant',
        role: 'assistant',
        text: waiting ? (doing ? doing.replace(/…$/, '') : live.phase === 'queued' ? 'В очереди' : 'Ассистент отвечает') : live.text,
        images: [],
        note: waiting ? '' : doing,
        cls: waiting ? 'typing' : 'live',
      });
    }
  }
  return items;
}

export class ChatView {
  constructor({ scroller, list, emptyNote, historyNote, latestButton, onNeedOlder }) {
    Object.assign(this, { scroller, list, emptyNote, historyNote, latestButton, onNeedOlder });
    this.nodes = new Map(); // key -> { li, text, images, meta, sig }
    this.firstId = null;

    // following — «пользователь читает с конца»: новые сообщения и рост содержимого прокручивают ленту.
    // Выключается ТОЛЬКО когда пользователь сам прокрутил вверх и ушёл от нижней границы; включается,
    // когда он вернулся вниз. По самому факту «сейчас не у низа» судить нельзя: содержимое растёт
    // после отрисовки (картинка догрузилась), и запоздавшее событие scroll увидело бы разрыв,
    // которого пользователь не создавал.
    this.following = true;
    this.lastTop = 0;
    this.scroller.addEventListener(
      'scroll',
      () => {
        const top = this.scroller.scrollTop;
        const wentUp = top < this.lastTop - 1;
        this.lastTop = top;
        if (this.atBottom()) this.following = true;
        else if (wentUp) this.following = false;
        this.updateLatestButton();
        if (top < 160) this.onNeedOlder();
      },
      { passive: true },
    );
    this.latestButton?.addEventListener('click', () => {
      this.scroller.focus({ preventScroll: true });
      this.scrollToBottom();
    });

    // Рост содержимого (картинки, перенос строк, высота поля ввода) — повод остаться внизу, если следуем.
    if (typeof ResizeObserver === 'function') {
      this.resizeObserver = new ResizeObserver(() => this.followIfNotScrolledUp());
      this.resizeObserver.observe(this.list);
      this.resizeObserver.observe(this.scroller);
    }
  }

  /**
   * Прокрутить вниз, если пользователь читает с конца. Событие scroll приходит позже, чем данные
   * потока, поэтому одного флага мало: если позиция уже ушла выше той, где лента осталась после
   * нашей последней прокрутки, и до низа далеко — пользователь прокрутил вверх, не мешаем ему.
   */
  followIfNotScrolledUp() {
    if (this.following && this.scroller.scrollTop < this.lastTop - 1 && !this.atBottom()) {
      this.following = false;
    }
    if (this.following) this.scrollToBottom();
    else this.updateLatestButton();
  }

  atBottom() {
    const s = this.scroller;
    return s.scrollHeight - s.scrollTop - s.clientHeight < 48;
  }

  updateLatestButton() {
    if (this.latestButton) this.latestButton.hidden = this.scroller.clientHeight === 0 || this.atBottom();
  }

  scrollToBottom() {
    this.following = true;
    this.scroller.scrollTop = this.scroller.scrollHeight;
    this.lastTop = this.scroller.scrollTop;
    this.updateLatestButton();
  }

  setLoadingOlder(loading) {
    this.historyNote.hidden = !loading;
  }

  /** Содержимое не заполняет область сообщений: прокруткой старую историю не вызвать. */
  needsMore() {
    return this.scroller.scrollHeight - this.scroller.clientHeight < 160;
  }

  /** Полная сверка DOM с состоянием. */
  render(state, { forceBottom = false } = {}) {
    const items = buildItems(state);
    const s = this.scroller;
    const prevHeight = s.scrollHeight;
    const prevTop = s.scrollTop;
    const firstId = state.messages.length ? state.messages[0].id : null;
    const prepended = this.firstId !== null && firstId !== null && firstId < this.firstId;
    this.firstId = firstId;

    const wanted = new Set(items.map((i) => i.key));
    for (const [key, node] of this.nodes) {
      if (!wanted.has(key)) {
        node.li.remove();
        this.nodes.delete(key);
      }
    }
    items.forEach((item, index) => {
      let node = this.nodes.get(item.key);
      if (!node) {
        node = this.createNode(item.role);
        this.nodes.set(item.key, node);
      }
      this.updateNode(node, item);
      if (this.list.children[index] !== node.li) this.list.insertBefore(node.li, this.list.children[index] ?? null);
    });
    this.emptyNote.hidden = items.length > 0;

    if (forceBottom) {
      this.scrollToBottom();
      return;
    }
    if (!this.following && prepended) {
      s.scrollTop = prevTop + (s.scrollHeight - prevHeight); // не «прыгать» после подгрузки истории
      this.lastTop = s.scrollTop;
    }
    this.followIfNotScrolledUp();
  }

  /** Быстрый путь для потока: обновился только текст живого ответа. */
  updateLiveText(text) {
    const node = this.nodes.get('live-assistant');
    if (!node || node.li.classList.contains('typing')) return false;
    if (node.text.textContent !== text) node.text.textContent = text;
    this.followIfNotScrolledUp();
    return true;
  }

  createNode(role) {
    const li = document.createElement('li');
    li.className = `msg msg-${role === 'user' ? 'user' : 'assistant'}`;
    const bubble = document.createElement('div');
    bubble.className = 'bubble';
    const text = document.createElement('div');
    text.className = 'text';
    const images = document.createElement('div');
    images.className = 'images';
    const meta = document.createElement('div');
    meta.className = 'meta';
    bubble.append(text, images, meta);
    li.append(bubble);
    return { li, text, images, meta, sig: '' };
  }

  updateNode(node, item) {
    const base = node.li.classList.contains('msg-user') ? 'msg msg-user' : 'msg msg-assistant';
    const className = item.cls ? `${base} ${item.cls}` : base;
    if (node.li.className !== className) node.li.className = className;
    if (node.text.textContent !== item.text) node.text.textContent = item.text;
    if (node.meta.textContent !== item.note) node.meta.textContent = item.note;

    const sources = item.images.map(imageSrc).filter(Boolean);
    const sig = sources.join('|');
    if (sig !== node.sig) {
      node.sig = sig;
      node.images.replaceChildren(
        ...sources.map((src) => {
          const img = document.createElement('img');
          img.src = src;
          img.alt = 'Изображение';
          img.decoding = 'async';
          return img; // рост после загрузки подхватывает ResizeObserver (см. конструктор)
        }),
      );
    }
  }
}
