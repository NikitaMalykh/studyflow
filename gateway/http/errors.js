export const ERROR_STATUS = Object.freeze({
  bad_request: 400,
  unauthorized: 401,
  forbidden: 403,
  not_found: 404,
  turn_in_progress: 409,
  length_required: 411,
  payload_too_large: 413,
  unsupported_media_type: 415,
  empty_message: 422,
  text_too_long: 422,
  too_many_images: 422,
  invalid_image: 422,
  invalid_request: 422,
  rate_limited: 429,
  internal: 500,
  upstream_error: 502,
  busy: 503,
  service_unavailable: 503,
  auth_unavailable: 503,
});

/** Ошибка с публичным кодом; обработчик верхнего уровня превращает её в ответ. */
export class HttpError extends Error {
  constructor(code, { status, headers } = {}) {
    super(code);
    this.name = 'HttpError';
    this.code = code;
    this.status = status ?? ERROR_STATUS[code] ?? 500;
    this.headers = headers ?? null;
  }
}

/** Сервис авторизации не ответил внятно: это не «не вошёл», а «не знаем». */
export class AuthUnavailable extends Error {
  constructor(reason = 'auth unavailable') {
    super(reason);
    this.name = 'AuthUnavailable';
  }
}

/** llm-server недоступен (отказ соединения, таймаут, обрыв до ответа). */
export class UpstreamUnavailable extends Error {
  constructor(reason = 'upstream unavailable') {
    super(reason);
    this.name = 'UpstreamUnavailable';
  }
}

export function sendJson(res, status, body, headers) {
  if (res.headersSent || res.writableEnded) return;
  const payload = Buffer.from(JSON.stringify(body), 'utf8');
  res.writeHead(status, {
    'Content-Type': 'application/json; charset=utf-8',
    'Content-Length': payload.length,
    ...headers,
  });
  res.end(payload);
}

export function sendError(res, code, headers) {
  sendJson(res, ERROR_STATUS[code] ?? 500, { error: { code } }, headers);
}

export function redirect(res, location, status = 302) {
  if (res.headersSent || res.writableEnded) return;
  res.writeHead(status, { Location: location, 'Content-Length': 0 });
  res.end();
}

const escapeHtml = (s) =>
  String(s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);

/** Простая страница с сообщением. Тексты — только наши. */
export function sendMessagePage(res, status, title, text, headers) {
  if (res.headersSent || res.writableEnded) return;
  const html = `<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>${escapeHtml(title)}</title>
<link rel="stylesheet" href="/index.css">
</head>
<body>
<main class="gate">
<h1>${escapeHtml(title)}</h1>
<p>${escapeHtml(text)}</p>
<p><a class="button" href="/">На главную</a></p>
</main>
</body>
</html>
`;
  const payload = Buffer.from(html, 'utf8');
  res.writeHead(status, {
    'Content-Type': 'text/html; charset=utf-8',
    'Content-Length': payload.length,
    ...headers,
  });
  res.end(payload);
}
