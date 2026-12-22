import path from 'node:path';
import { fileURLToPath } from 'node:url';

export const DEV_INTERNAL_TOKEN = 'dev-internal-token-not-for-production';

const GATEWAY_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');

export class ConfigError extends Error {
  constructor(problems) {
    super(problems.join('\n'));
    this.name = 'ConfigError';
    this.problems = problems;
  }
}

const isPlainObject = (v) => v !== null && typeof v === 'object' && !Array.isArray(v) && !(v instanceof Set);

function deepFreeze(obj) {
  if (obj && typeof obj === 'object' && !Object.isFrozen(obj)) {
    Object.freeze(obj);
    for (const value of Object.values(obj)) deepFreeze(value);
  }
  return obj;
}

/** Слияние overrides поверх base на два уровня вложенности (для тестов и тонкой настройки). */
function merge(base, overrides) {
  const result = { ...base };
  for (const [key, value] of Object.entries(overrides)) {
    result[key] = isPlainObject(value) && isPlainObject(base[key]) ? { ...base[key], ...value } : value;
  }
  return result;
}

export function loadConfig(env = process.env, overrides = {}) {
  const problems = [];
  const raw = (name) => {
    const v = env[name];
    return v === undefined || String(v).trim() === '' ? undefined : String(v).trim();
  };
  const intVar = (name, def, min, max) => {
    const v = raw(name);
    if (v === undefined) return def;
    if (!/^\d+$/.test(v) || Number(v) < min || Number(v) > max) {
      problems.push(`${name}: ожидается целое число от ${min} до ${max}, получено «${v}»`);
      return def;
    }
    return Number(v);
  };
  const urlVar = (name, value, { origin = false, httpsOnly = false } = {}) => {
    let u;
    try {
      u = new URL(value);
    } catch {
      problems.push(`${name}: «${value}» — не адрес`);
      return value;
    }
    if (u.protocol !== 'http:' && u.protocol !== 'https:') {
      problems.push(`${name}: допустимы только http и https`);
    } else if (httpsOnly && u.protocol !== 'https:') {
      problems.push(`${name}: требуется https, получено «${value}»`);
    }
    if (u.username || u.password) problems.push(`${name}: адрес не должен содержать логин и пароль`);
    if (origin && (u.pathname !== '/' || u.search || u.hash)) {
      problems.push(`${name}: нужен адрес без пути (https://хост), получено «${value}»`);
    }
    return origin ? u.origin : u.href.replace(/\/+$/, '');
  };

  const envMode = raw('STUDYFLOW_ENV') ?? 'dev';
  if (envMode !== 'dev' && envMode !== 'production') {
    problems.push(`STUDYFLOW_ENV: допустимо dev или production, получено «${envMode}»`);
  }
  const production = envMode === 'production';

  const port = intVar('PORT', 3000, 0, 65535);
  const host = raw('HOST') ?? '127.0.0.1';
  const publicOrigin = urlVar('PUBLIC_ORIGIN', raw('PUBLIC_ORIGIN') ?? `http://localhost:${port || 3000}`, {
    origin: true,
    httpsOnly: production,
  });
  const llmServerUrl = urlVar('LLM_SERVER_URL', raw('LLM_SERVER_URL') ?? 'http://127.0.0.1:8100');

  const internalToken = raw('INTERNAL_TOKEN') ?? DEV_INTERNAL_TOKEN;
  if (production) {
    if (raw('INTERNAL_TOKEN') === undefined || internalToken === DEV_INTERNAL_TOKEN) {
      problems.push('INTERNAL_TOKEN: в production нужен собственный секрет, значение по умолчанию запрещено');
    } else if (internalToken.length < 16) {
      problems.push('INTERNAL_TOKEN: в production секрет должен быть не короче 16 символов');
    }
  }

  const authMode = raw('AUTH_MODE') ?? 'dev';
  if (!['dev', 'external'].includes(authMode)) {
    problems.push('AUTH_MODE: допустимо dev или external');
  }
  if (production && authMode !== 'external') {
    problems.push('Для production требуется AUTH_MODE=external');
  }

  let externalAuth = null;
  if (authMode === 'external') {
    const endpoint = (key) => {
      const value = raw(key);
      if (!value) {
        problems.push(`${key}: укажите HTTPS-адрес`);
        return;
      }
      urlVar(key, value, { httpsOnly: true });
      return value;
    };
    const cookie = raw('AUTH_COOKIE_NAME');
    if (!cookie || !/^[a-zA-Z0-9_.-]+$/.test(cookie) || cookie === 'studyflow_dev') {
      problems.push('AUTH_COOKIE_NAME: укажите имя cookie внешней сессии');
    }
    externalAuth = {
      cookie,
      session: endpoint('AUTH_SESSION_URL'),
      login: endpoint('AUTH_LOGIN_URL'),
      logout: endpoint('AUTH_LOGOUT_URL'),
    };
  }

  const trustedProxies = new Set((raw('TRUSTED_PROXIES') ?? '').split(',').map((s) => s.trim()).filter(Boolean));
  const logLevel = raw('LOG_LEVEL') ?? 'info';
  if (!['debug', 'info', 'warn', 'error', 'silent'].includes(logLevel)) {
    problems.push(`LOG_LEVEL: допустимо debug, info, warn, error, silent, получено «${logLevel}»`);
  }

  if (problems.length) throw new ConfigError(problems);

  const base = {
    env: envMode,
    production,
    host,
    port,
    publicOrigin,
    llmServerUrl,
    internalToken,
    authMode,
    externalAuth,
    trustedProxies,
    logLevel,

    // Лимиты и таймауты.
    maxBodyBytes: 52 * 1024 * 1024, // тело POST /api/chat/messages
    uploadIdleMs: 30_000, // клиент не присылал байты дольше — обрываем загрузку
    upstreamResponseMs: 90_000, // ответ llm-server после полной загрузки
    jsonTimeoutMs: 10_000, // обычные JSON-вызовы к llm-server
    requestTimeoutMs: 600_000, // потолок на приём всего запроса
    maxStreams: 300, // одновременных SSE-стримов на весь шлюз
    eventsHeadersTimeoutMs: 10_000, // сколько ждём заголовки ответа llm-server на открытие стрима
    sessionRecheckMs: 60_000, // перепроверка сессии на открытом стриме
    authTimeoutMs: 3_000,
    authCache: { positiveMs: 30_000, negativeMs: 5_000, maxEntries: 5_000 },
    rate: {
      message: { capacity: 6, perMinute: 12 }, // сообщения
      api: { capacity: 30, perMinute: 120 }, // прочие запросы API
      // Картинки ленты — отдельно, чтобы не съедать «Стоп», историю и план. Ёмкость покрывает
      // худший экран: hello (30 сообщений, ≈15 своих по 5 картинок) и страница истории (столько же).
      attachment: { capacity: 150, perMinute: 600 },
      maxKeys: 10_000,
    },
    limitsInfo: { max_text_chars: 16000, max_images: 5, max_image_bytes: 10 * 1024 * 1024 },
    staticRoots: {
      public: path.join(GATEWAY_ROOT, '..', 'frontend', 'public'),
      protected: path.join(GATEWAY_ROOT, '..', 'frontend', 'protected'),
    },
  };

  return deepFreeze(merge(base, overrides));
}
