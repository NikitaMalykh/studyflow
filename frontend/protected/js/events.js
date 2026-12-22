import { FrameParser, parseJson, reconnectDelay } from './sse.js';

export const SILENCE_MS = 40_000;
export const HIDDEN_MS = 60_000;

export class EventStream {
  constructor({
    url = '/api/chat/events',
    fetchImpl = (...args) => globalThis.fetch(...args),
    onEvent = () => {},
    onStatus = () => {},
    onUnauthorized = () => {},
    onFatal = () => {},
    onBye = () => {},
    setTimer = (fn, ms) => setTimeout(fn, ms),
    clearTimer = (id) => clearTimeout(id),
    random = Math.random,
    silenceMs = SILENCE_MS,
    hiddenMs = HIDDEN_MS,
  } = {}) {
    Object.assign(this, { url, fetchImpl, onEvent, onStatus, onUnauthorized, onFatal, onBye, setTimer, clearTimer, random, silenceMs, hiddenMs });
    this.attempt = 0;
    this.minDelayMs = 0; // нижняя граница ближайшей задержки (Retry-After при 429)
    this.generation = 0; // номер текущего подключения; устаревшие подключения себя прекращают
    this.controller = null;
    this.retryTimer = null;
    this.silenceTimer = null;
    this.hiddenTimer = null;
    this.state = 'idle'; // idle | running | paused | stopped
  }

  /** Запустить (или перезапустить после остановки) и подключиться сейчас. */
  start() {
    this.state = 'running';
    this.attempt = 0;
    this.connectNow();
  }

  /** Окончательно остановить: без переподключений. */
  stop() {
    this.state = 'stopped';
    this.teardown();
  }

  /** Закрыть соединение без переподключения (вкладка в фоне). */
  pause() {
    if (this.state !== 'running') return;
    this.state = 'paused';
    this.teardown();
    this.onStatus('paused');
  }

  /** Подключиться заново, если стрим стоял на паузе. */
  resume() {
    if (this.state !== 'paused') return;
    this.state = 'running';
    this.attempt = 0;
    this.connectNow();
  }

  /** Принудительное переподключение (например, исход отправки неизвестен). */
  reconnectNow() {
    if (this.state !== 'running') return;
    this.connectNow();
  }

  /** Сообщить о видимости вкладки: скрыта дольше hiddenMs — стрим закрывается. */
  setHidden(hidden) {
    this.clearTimer(this.hiddenTimer);
    this.hiddenTimer = null;
    if (hidden) {
      this.hiddenTimer = this.setTimer(() => this.pause(), this.hiddenMs);
    } else {
      this.resume();
    }
  }

  teardown() {
    this.generation += 1;
    this.clearTimer(this.retryTimer);
    this.clearTimer(this.silenceTimer);
    this.clearTimer(this.hiddenTimer);
    this.retryTimer = this.silenceTimer = this.hiddenTimer = null;
    this.controller?.abort();
    this.controller = null;
  }

  connectNow() {
    this.generation += 1;
    this.clearTimer(this.retryTimer);
    this.clearTimer(this.silenceTimer);
    this.retryTimer = this.silenceTimer = null;
    this.controller?.abort();
    this.run(this.generation).catch(() => {}); // run сам обрабатывает все ошибки
  }

  scheduleRetry(gen) {
    if (gen !== this.generation || this.state !== 'running') return;
    this.onStatus('offline');
    const delay = Math.max(reconnectDelay(this.attempt, this.random), this.minDelayMs);
    this.minDelayMs = 0;
    this.attempt += 1;
    this.retryTimer = this.setTimer(() => {
      if (gen === this.generation && this.state === 'running') this.connectNow();
    }, delay);
  }

  armSilence(gen, controller) {
    this.clearTimer(this.silenceTimer);
    this.silenceTimer = this.setTimer(() => {
      if (gen === this.generation) controller.abort(); // тишина: дальше сработает переподключение
    }, this.silenceMs);
  }

  async run(gen) {
    const controller = new AbortController();
    this.controller = controller;
    this.onStatus(this.attempt === 0 ? 'connecting' : 'offline');
    let stopForGood = false;
    try {
      const res = await this.fetchImpl(this.url, {
        credentials: 'same-origin',
        cache: 'no-store',
        headers: { Accept: 'text/event-stream' },
        signal: controller.signal,
      });
      if (gen !== this.generation) return;
      if (res.status === 401) {
        this.state = 'stopped';
        this.onStatus('error');
        this.onUnauthorized();
        return;
      }
      if (!res.ok) {
        if (res.status === 429) {
          // «Слишком часто» — не окончательный отказ: после всплеска переподключений вкладка не должна
          // замолчать навсегда. Повторяем с обычной задержкой, но не раньше Retry-After.
          this.minDelayMs = retryAfterMs(res);
          throw new Error('http 429');
        }
        if (res.status >= 400 && res.status < 500) {
          this.state = 'stopped';
          this.onStatus('error');
          this.onFatal(res.status, await readErrorCode(res));
          return;
        }
        throw new Error(`http ${res.status}`);
      }
      const reader = res.body.getReader();
      const decoder = new TextDecoder();
      const parser = new FrameParser();
      this.armSilence(gen, controller);
      for (;;) {
        const { value, done } = await reader.read();
        if (gen !== this.generation) return;
        if (done) break;
        for (const frame of parser.push(decoder.decode(value, { stream: true }))) {
          this.armSilence(gen, controller);
          const data = parseJson(frame.data);
          if (frame.event === 'hello') {
            this.attempt = 0;
            this.onStatus('online');
          }
          if (frame.event === 'bye' && data?.reason === 'too_many_streams') {
            stopForGood = true;
            this.state = 'stopped';
            this.onStatus('bye');
            this.onBye(data.reason);
            controller.abort();
            return;
          }
          if (data !== null) this.onEvent(frame.event, data);
        }
      }
    } catch (err) {
      if (gen !== this.generation || stopForGood) return;
    } finally {
      if (gen === this.generation) this.clearTimer(this.silenceTimer);
    }
    if (gen === this.generation && !stopForGood) this.scheduleRetry(gen);
  }
}

/** Retry-After в секундах → мс (не больше минуты); нет или не число → 0. */
function retryAfterMs(res) {
  const seconds = Number(res.headers?.get?.('retry-after'));
  return Number.isFinite(seconds) && seconds > 0 ? Math.min(seconds, 60) * 1000 : 0;
}

async function readErrorCode(res) {
  try {
    const body = await res.json();
    return typeof body?.error?.code === 'string' ? body.error.code : null;
  } catch {
    return null;
  }
}
