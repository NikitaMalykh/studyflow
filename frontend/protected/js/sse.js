/**
 * Накопительный разборщик кадров. Подаёте строки (уже декодированные из UTF-8),
 * получаете готовые кадры {event, data}. Границы кусков могут проходить где угодно:
 * внутри строки, между \r и \n.
 */
export class FrameParser {
  constructor() {
    this.buffer = '';
    this.eventName = '';
    this.dataLines = [];
    this.first = true;
  }

  push(text) {
    if (this.first) {
      this.first = false;
      if (text.charCodeAt(0) === 0xfeff) text = text.slice(1); // BOM в начале потока
    }
    const buf = this.buffer + text;
    const frames = [];
    let start = 0;
    for (let i = 0; i < buf.length; i += 1) {
      const ch = buf[i];
      if (ch !== '\n' && ch !== '\r') continue;
      if (ch === '\r' && i === buf.length - 1) break; // возможно, дальше придёт \n
      this.line(buf.slice(start, i), frames);
      if (ch === '\r' && buf[i + 1] === '\n') i += 1;
      start = i + 1;
    }
    this.buffer = buf.slice(start);
    return frames;
  }

  line(line, frames) {
    if (line === '') {
      if (this.dataLines.length > 0) {
        frames.push({ event: this.eventName || 'message', data: this.dataLines.join('\n') });
      }
      this.eventName = '';
      this.dataLines = [];
      return;
    }
    if (line[0] === ':') return; // комментарий
    const colon = line.indexOf(':');
    const field = colon === -1 ? line : line.slice(0, colon);
    let value = colon === -1 ? '' : line.slice(colon + 1);
    if (value[0] === ' ') value = value.slice(1);
    if (field === 'event') this.eventName = value;
    else if (field === 'data') this.dataLines.push(value);
    // id и retry нам не нужны: состояние восстанавливается событием hello.
  }
}

/** JSON из data кадра или null, если это не JSON. */
export function parseJson(text) {
  try {
    return JSON.parse(text);
  } catch {
    return null;
  }
}

/**
 * Задержка перед попыткой переподключения (мс): 0,5 с, затем ×2 до 10 с, разброс ±30 %.
 * attempt начинается с 0; после получения hello счётчик сбрасывается.
 */
export function reconnectDelay(attempt, random = Math.random) {
  const base = Math.min(500 * 2 ** attempt, 10_000);
  const jitter = 1 + (random() * 2 - 1) * 0.3;
  return Math.round(base * jitter);
}
