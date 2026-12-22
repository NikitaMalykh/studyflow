import crypto from 'node:crypto';
import { AuthUnavailable, redirect } from '../http/errors.js';
import { cookieValue } from './cookies.js';

const TOKEN_RE = /^[A-Za-z0-9._~+%=-]{1,4096}$/;
const SUBJECT_RE = /^[A-Za-z0-9._@:-]{1,119}$/;
const MAX_OUTBOUND = 100; // одновременных запросов к сервису авторизации
const MAX_BODY = 16 * 1024;

function toUser(data) {
  const { id, email } = data ?? {};
  if (typeof id !== 'string' || !SUBJECT_RE.test(id)) throw new AuthUnavailable('bad user id');
  if (typeof email !== 'string' || email.length < 3 || email.length > 254 || /[\u0000-\u001f\u007f]/.test(email)) {
    throw new AuthUnavailable('bad email');
  }
  return Object.freeze({ id: `external:${id}`, email });
}

export function createExternalAuth(config, { fetchImpl = globalThis.fetch, now = Date.now, logger } = {}) {
  const { cookie, session, login, logout } = config.externalAuth;
  const { positiveMs, negativeMs, maxEntries } = config.authCache;
  const cache = new Map(); // sha256(token) -> { until, user|null }
  const inflight = new Map(); // sha256(token) -> Promise
  let outbound = 0;

  function remember(key, user, ttl) {
    cache.delete(key);
    cache.set(key, { until: now() + ttl, user });
    while (cache.size > maxEntries) cache.delete(cache.keys().next().value);
  }

  async function lookup(token, key) {
    if (outbound >= MAX_OUTBOUND) throw new AuthUnavailable('too many concurrent checks');
    outbound += 1;
    try {
      let res;
      try {
        res = await fetchImpl(session, {
          method: 'GET',
          headers: { cookie: `${cookie}=${token}`, accept: 'application/json' },
          redirect: 'manual',
          signal: AbortSignal.timeout(config.authTimeoutMs),
        });
      } catch (err) {
        throw new AuthUnavailable(err?.name === 'TimeoutError' ? 'timeout' : 'network error');
      }
      if (res.status !== 200) {
        await res.body?.cancel().catch(() => {});
        if (res.status === 401 || res.status === 403) {
          remember(key, null, negativeMs);
          return null;
        }
        throw new AuthUnavailable(`status ${res.status}`);
      }
      let data;
      try {
        const text = await res.text();
        if (text.length > MAX_BODY) throw new Error('too large');
        data = JSON.parse(text);
      } catch {
        throw new AuthUnavailable('unreadable body');
      }
      const user = toUser(data);
      remember(key, user, positiveMs);
      return user;
    } finally {
      outbound -= 1;
    }
  }

  /** Пользователь запроса, null (не вошёл) или AuthUnavailable (проверить не удалось). */
  async function authenticate(req) {
    const token = cookieValue(req.headers.cookie, cookie, TOKEN_RE);
    if (!token) return null;
    const key = crypto.createHash('sha256').update(token).digest('hex');
    const hit = cache.get(key);
    if (hit && hit.until > now()) return hit.user;
    let pending = inflight.get(key);
    if (!pending) {
      pending = lookup(token, key).finally(() => inflight.delete(key));
      inflight.set(key, pending);
    }
    try {
      return await pending;
    } catch (err) {
      if (err instanceof AuthUnavailable) logger?.warn('auth check failed', { reason: err.message });
      throw err;
    }
  }

  return {
    authenticate,
    logoutUrl: () => '/logout',
    handleLogin: (_req, res) => redirect(res, login),
    handleLogout: (_req, res) => redirect(res, logout),
  };
}
