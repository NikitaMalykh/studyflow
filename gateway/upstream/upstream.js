import http from 'node:http';
import https from 'node:https';
import { Transform, pipeline } from 'node:stream';
import { HttpError, UpstreamUnavailable, sendError, sendJson } from '../http/errors.js';
import { capDrain, collectText } from '../http/http-util.js';
import { USER_ID_RE } from '../http/validate.js';

const MAX_JSON = 8 * 1024 * 1024; // history до 100 сообщений по 16 000 символов с запасом
const MAX_ERROR_BODY = 64 * 1024;
const MAX_ATTACHMENT = 20 * 1024 * 1024;
const EXPECT_FALLBACK_MS = 1000; // не дождались «100 Continue» — начинаем передачу тела сами
const DRAIN_SLACK = 1024 * 1024;

/** Какие коды ошибок апстрима пропускаются клиенту (по статусам). Остальное — upstream_error. */
const PASS_ERRORS = Object.freeze({
  400: new Set(['bad_request']),
  404: new Set(['not_found']),
  409: new Set(['turn_in_progress']),
  413: new Set(['payload_too_large']),
  415: new Set(['unsupported_media_type']),
  422: new Set(['empty_message', 'text_too_long', 'too_many_images', 'invalid_image', 'invalid_request']),
  429: new Set(['rate_limited']),
  503: new Set(['busy', 'service_unavailable']),
});

/** Для каждого маршрута разрешены свои пары статуса и кода ошибки. Неожиданные пары дают 502. */
export const PLAN_ERRORS = Object.freeze({
  404: new Set(['not_found']), // планировщик выключен: ошибкой не считается, панель просто скрывается
  429: new Set(['rate_limited']),
  503: new Set(['service_unavailable']),
});

export const CONFIRM_ERRORS = Object.freeze({
  400: new Set(['bad_request']), // апстрим не принял вид идентификаторов
  429: new Set(['rate_limited']),
  503: new Set(['service_unavailable']),
});

export const TIMEZONE_ERRORS = Object.freeze({
  400: new Set(['bad_request']),
  404: new Set(['not_found']), // планировщик выключен: пояс не записан
  409: new Set(['turn_in_progress']), // идёт ход: повторить после его turn_end
  422: new Set(['invalid_request']), // неизвестный пояс
  429: new Set(['rate_limited']),
  503: new Set(['service_unavailable']),
});

export const TASK_NOTE_ERRORS = Object.freeze({
  400: new Set(['bad_request']),
  404: new Set(['not_found']), // планировщик выключен, задачи нет или она удалена
  422: new Set(['invalid_request']), // номер задачи, символ \0 или длина заметки
  429: new Set(['rate_limited']),
  503: new Set(['service_unavailable']),
});

const UPSTREAM_ERROR = Object.freeze({ status: 502, body: { error: { code: 'upstream_error' } }, bad: true });

/** Проверяем статус и код ошибки до передачи ответа клиенту. Retry-After учитываем только для 429. */
export function classifyJson(status, text, { success = [200], retryAfter, allow = PASS_ERRORS } = {}) {
  let body;
  try {
    body = JSON.parse(text);
  } catch {
    return UPSTREAM_ERROR;
  }
  if (success.includes(status)) {
    return body !== null && typeof body === 'object' && !Array.isArray(body) ? { status, body } : UPSTREAM_ERROR;
  }
  const code = body?.error?.code;
  if (allow[status]?.has(code)) {
    const out = { status, body: { error: { code } } };
    if (status === 429 && /^\d{1,4}$/.test(String(retryAfter ?? ''))) out.headers = { 'Retry-After': String(retryAfter) };
    return out;
  }
  return UPSTREAM_ERROR;
}

/** TurnInfo наружу — только известные поля; прочее (в том числе лишнее от апстрима) отбрасывается. */
function shapeTurnInfo(out) {
  if (out.status !== 200 && out.status !== 202) return out;
  const b = out.body;
  const um = b.user_message;
  if (typeof b.turn_id !== 'string' || typeof b.client_msg_id !== 'string' || typeof b.state !== 'string' || !um || typeof um !== 'object') {
    return UPSTREAM_ERROR;
  }
  return { status: out.status, body: { turn_id: b.turn_id, client_msg_id: b.client_msg_id, state: b.state, user_message: um } };
}

export function createUpstream(config, logger) {
  const base = new URL(config.llmServerUrl);
  const lib = base.protocol === 'https:' ? https : http;
  const agent = new lib.Agent({ keepAlive: false });
  const hostname = base.hostname.replace(/^\[|\]$/g, '');
  const prefix = base.pathname.replace(/\/+$/, '');

  /** Исходящий запрос к llm-server с обязательными заголовками. Вызывающий вешает обработчики. */
  function request(user, { method, path, headers = {}, timeout } = {}) {
    if (!USER_ID_RE.test(user.id)) throw new Error('invalid user id');
    return lib.request({
      hostname,
      port: base.port || undefined,
      method,
      path: prefix + path,
      agent,
      timeout,
      headers: { ...headers, 'x-internal-token': config.internalToken, 'x-user-id': user.id, connection: 'close' },
    });
  }

  /** JSON-вызов: { status, text, retryAfter } или UpstreamUnavailable. */
  function callJson(user, method, path, body, { timeoutMs = config.jsonTimeoutMs } = {}) {
    return new Promise((resolve, reject) => {
      const payload = body === undefined ? null : Buffer.from(JSON.stringify(body), 'utf8');
      const req = request(user, {
        method,
        path,
        headers: payload ? { 'content-type': 'application/json', 'content-length': String(payload.length) } : {},
      });
      let settled = false;
      const timer = setTimeout(() => req.destroy(new Error('timeout')), timeoutMs);
      const finish = (fn, value) => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        fn(value);
      };
      req.on('error', (err) => finish(reject, new UpstreamUnavailable(err.code || err.message)));
      req.on('response', (res) => {
        collectText(res, MAX_JSON).then(
          (text) => finish(resolve, { status: res.statusCode, text, retryAfter: res.headers['retry-after'] }),
          (err) => finish(reject, new UpstreamUnavailable(err.message)),
        );
      });
      req.end(payload ?? undefined);
    });
  }

  /**
   * Передаём multipart потоком после 100 Continue или таймаута EXPECT_FALLBACK_MS.
   * При раннем ответе сервера дочитываем тело без пересылки, чтобы клиент получил ответ.
   * Содержимое проверяет backend. Шлюз ограничивает размер и время простоя.
   */
  function postMessage({ req, res, user, clientMsgId, contentType, length }) {
    return new Promise((resolve) => {
      let responded = false; // клиенту уже ответили (или отвечать некому)
      let started = false; // передача тела началась
      let gotResponse = false; // заголовки ответа апстрима пришли
      let idleTimer = null;
      let expectTimer = null;

      const upReq = request(user, {
        method: 'POST',
        path: '/internal/chat/turns',
        timeout: config.upstreamResponseMs,
        headers: {
          'content-type': contentType,
          'content-length': String(length),
          'x-client-msg-id': clientMsgId,
          expect: '100-continue',
        },
      });

      const finish = () => {
        clearTimeout(idleTimer);
        clearTimeout(expectTimer);
        resolve();
      };
      /** Ответить клиенту ошибкой (если ещё не отвечали) и закончить с апстримом. */
      const fail = (code) => {
        if (!responded) {
          responded = true;
          sendError(res, code);
        }
        upReq.destroy();
        finish();
      };
      const armIdle = () => {
        clearTimeout(idleTimer);
        idleTimer = setTimeout(() => {
          if (responded) return;
          // Клиент завис посреди загрузки: отвечаем и закрываем соединение после ответа.
          res.once('finish', () => req.socket?.destroy());
          fail('bad_request');
        }, config.uploadIdleMs);
      };

      let received = 0;
      const counter = new Transform({
        transform(chunk, enc, cb) {
          received += chunk.length;
          armIdle();
          if (received > length || received > config.maxBodyBytes) return cb(new HttpError('payload_too_large'));
          return cb(null, chunk);
        },
        flush(cb) {
          // Тело получено целиком: дальше ожидание ограничивает только upstreamResponseMs.
          clearTimeout(idleTimer);
          cb();
        },
      });

      const startBody = () => {
        if (started || responded) return;
        started = true;
        clearTimeout(expectTimer);
        armIdle();
        pipeline(req, counter, upReq, (err) => {
          if (!err || responded) return;
          if (err instanceof HttpError) {
            fail(err.code); // превышен размер: остаток тела дочитает и выбросит http-сервер
          } else {
            // Клиент оборвал загрузку (или сбой чтения): апстрим уже оборван pipeline, отвечать некому.
            responded = true;
            upReq.destroy();
            finish();
          }
        });
      };

      upReq.once('continue', startBody);
      expectTimer = setTimeout(startBody, EXPECT_FALLBACK_MS);
      upReq.on('timeout', () => upReq.destroy(new Error('upstream timeout')));
      upReq.on('error', (err) => {
        if (!responded && !gotResponse) {
          logger.warn('upstream request failed', { reason: err.code || err.message });
          fail('service_unavailable');
        }
      });
      upReq.on('response', (up) => {
        gotResponse = true;
        if (!started) {
          // Окончательный ответ без «100 Continue»: тело не отправляем, клиентскую загрузку дочитываем.
          started = true;
          clearTimeout(expectTimer);
          capDrain(req, config.maxBodyBytes + DRAIN_SLACK);
        }
        collectText(up, MAX_ERROR_BODY).then(
          (text) => {
            if (responded) return finish();
            responded = true;
            const out = shapeTurnInfo(
              classifyJson(up.statusCode, text, { success: [200, 202], retryAfter: up.headers['retry-after'] }),
            );
            if (out.bad) logger.warn('upstream response rejected', { status: up.statusCode, route: 'turns' });
            sendJson(res, out.status, out.body, out.headers);
            upReq.destroy();
            return finish();
          },
          () => fail('upstream_error'),
        );
      });
      // Клиент ушёл, пока мы ждали «100 Continue»: отвечать некому.
      req.once('close', () => {
        if (!started && !responded && !req.complete) {
          responded = true;
          upReq.destroy();
          finish();
        }
      });
      upReq.flushHeaders();
    });
  }

  /** GET /api/chat/attachments/:id → картинка потоком; ошибки — по белому списку. */
  function proxyAttachment(user, id, res) {
    return new Promise((resolve) => {
      const req = request(user, {
        method: 'GET',
        path: `/internal/chat/attachments/${id}`,
        timeout: 15_000,
      });
      res.on('close', () => {
        req.destroy();
        resolve();
      });
      req.on('timeout', () => req.destroy(new Error('timeout')));
      req.on('error', (err) => {
        logger.warn('attachment request failed', { reason: err.code || err.message });
        if (res.headersSent) res.destroy();
        else sendError(res, 'service_unavailable');
        resolve();
      });
      req.on('response', (up) => {
        const type = String(up.headers['content-type'] ?? '').split(';')[0].trim().toLowerCase();
        const size = Number(up.headers['content-length']);
        if (up.statusCode === 200 && type === 'image/jpeg' && !(size > MAX_ATTACHMENT)) {
          res.writeHead(200, {
            'Content-Type': 'image/jpeg',
            'Cache-Control': 'private, max-age=31536000, immutable',
            'Content-Disposition': 'inline',
            'Cross-Origin-Resource-Policy': 'same-origin',
            ...(Number.isFinite(size) ? { 'Content-Length': size } : {}),
          });
          up.on('error', () => res.destroy());
          up.pipe(res);
          return;
        }
        collectText(up, MAX_ERROR_BODY).then(
          (text) => {
            const out = classifyJson(up.statusCode, text);
            sendJson(res, out.status, out.body, out.headers);
          },
          () => sendError(res, 'upstream_error'),
        );
      });
      req.end();
    });
  }

  return { request, callJson, postMessage, proxyAttachment };
}
