export const CSP = [
  "default-src 'none'",
  "script-src 'self'",
  "style-src 'self'",
  "img-src 'self' blob:",
  "connect-src 'self'",
  "base-uri 'none'",
  "form-action 'self'",
  "frame-ancestors 'none'",
].join('; ');

/** Заголовки, которые ставятся на каждый ответ. Отдельные ответы могут их переопределить. */
export function applyBaseHeaders(res, config) {
  res.setHeader('Cache-Control', 'no-store');
  res.setHeader('X-Content-Type-Options', 'nosniff');
  res.setHeader('Referrer-Policy', 'same-origin');
  res.setHeader('X-Frame-Options', 'DENY');
  res.setHeader('Permissions-Policy', 'camera=(), microphone=(), geolocation=()');
  if (config.publicOrigin.startsWith('https://')) {
    res.setHeader('Strict-Transport-Security', 'max-age=31536000');
  }
}

/**
 * Изменяющий запрос (POST и т. п.) допустим, только если пришёл со своей страницы:
 * Origin строго равен PUBLIC_ORIGIN, а Sec-Fetch-Site (если браузер его прислал) — same-origin.
 * Origin берётся из настройки, а не из Host или X-Forwarded-*, которые подделываются.
 */
export function checkMutation(req, config) {
  if (req.headers.origin !== config.publicOrigin) return false;
  const site = req.headers['sec-fetch-site'];
  return site === undefined || site === 'same-origin';
}

/**
 * Чтение API (GET): если браузер прислал Sec-Fetch-Site, запрос должен быть со своей страницы
 * (same-origin) либо выполнен самим пользователем (none: адресная строка, «открыть в новой вкладке»).
 * same-site и cross-site отклоняются.
 */
export function checkRead(req) {
  const site = req.headers['sec-fetch-site'];
  return site === undefined || site === 'same-origin' || site === 'none';
}

/** Адрес клиента для журнала: X-Real-IP читается только от доверенного прокси (nginx). */
export function clientIp(req, config) {
  const peer = req.socket?.remoteAddress ?? '';
  const normalized = peer.startsWith('::ffff:') ? peer.slice(7) : peer;
  if (config.trustedProxies.has(normalized)) {
    const real = req.headers['x-real-ip'];
    if (typeof real === 'string' && real.length <= 64 && /^[0-9a-fA-F:.]+$/.test(real)) return real;
  }
  return normalized;
}
