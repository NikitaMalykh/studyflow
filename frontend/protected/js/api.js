export class ApiError extends Error {
  constructor(status, code, unknown = false) {
    super(code ?? `http_${status}`);
    this.name = 'ApiError';
    this.status = status;
    this.code = code;
    this.unknown = unknown;
  }
}

/** Код по статусу, если сервер не прислал JSON (например, HTML-страница ошибки nginx). */
function codeFromStatus(status) {
  if (status === 401) return 'unauthorized';
  if (status === 403) return 'forbidden';
  if (status === 404) return 'not_found';
  if (status === 413) return 'payload_too_large';
  if (status === 429) return 'rate_limited';
  return null;
}

async function call(path, options = {}) {
  let res;
  try {
    res = await fetch(path, { credentials: 'same-origin', cache: 'no-store', ...options });
  } catch {
    throw new ApiError(0, 'network', true);
  }
  if (res.ok) {
    try {
      return await res.json();
    } catch {
      throw new ApiError(res.status, 'upstream_error', true);
    }
  }
  let code = null;
  try {
    const body = await res.json();
    if (typeof body?.error?.code === 'string') code = body.error.code;
  } catch {
    /* тело не JSON */
  }
  const fromStatus = codeFromStatus(res.status);
  // 5xx без кода в теле — это отказ промежуточного звена (nginx): мог ли запрос дойти — неизвестно.
  const unknown = code === null && fromStatus === null && res.status >= 500;
  throw new ApiError(res.status, code ?? fromStatus ?? 'internal', unknown);
}

export const getSession = () => call('/api/session');

export const getHistory = (before, limit = 30) => call(`/api/chat/history?before=${encodeURIComponent(before)}&limit=${limit}`);

export const stopTurn = (turnId) =>
  call('/api/chat/stop', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ turn_id: turnId }),
  });

/** Очистить переписку с моделью (план и настройки остаются). Ленту обновит hello, который сервер пришлёт всем вкладкам. */
export const clearChat = () =>
  call('/api/chat/clear', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });

/** Plan: задачи, правила, занятое время и расписание. 404 — планировщик выключен. */
export const getPlan = () => call('/api/plan');

/**
 * Ответ на запрос подтверждения. 200 — «ответ принят», но не итог: итог приходит событием confirm_end.
 * Идентификаторы возвращаются в том виде, в каком пришли в событии confirm.
 */
export const confirmAction = ({ turnId, confirmId, accept }) =>
  call('/api/chat/confirm', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ turn_id: turnId, confirm_id: confirmId, accept: accept === true }),
  });

/** Часовой пояс браузера: { ok, timezone, applied }. 409 turn_in_progress — повторить после turn_end. */
export const putTimezone = (timezone) =>
  call('/api/plan/timezone', {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ timezone }),
  });

/** Примечание к задаче: { ok, task, note }. Пустой или пробельный текст удаляет примечание. */
export const putTaskNote = (task, note) =>
  call('/api/plan/task-note', {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ task, note }),
  });

/** Отправить сообщение: text и файлы-картинки — ничего больше (роль назначает сервер). Возвращает TurnInfo. */
export function sendMessage({ clientMsgId, text, files }) {
  const form = new FormData();
  if (text) form.append('text', text);
  for (const file of files) form.append('images', file, file.name || 'image');
  // Content-Type не задаём: браузер поставит multipart с boundary и сам посчитает Content-Length.
  return call('/api/chat/messages', { method: 'POST', headers: { 'X-Client-Msg-Id': clientMsgId }, body: form });
}

export function newClientMsgId() {
  if (globalThis.crypto?.randomUUID) return globalThis.crypto.randomUUID();
  const b = globalThis.crypto.getRandomValues(new Uint8Array(16));
  b[6] = (b[6] & 0x0f) | 0x40;
  b[8] = (b[8] & 0x3f) | 0x80;
  const h = [...b].map((x) => x.toString(16).padStart(2, '0')).join('');
  return `${h.slice(0, 8)}-${h.slice(8, 12)}-${h.slice(12, 16)}-${h.slice(16, 20)}-${h.slice(20)}`;
}
