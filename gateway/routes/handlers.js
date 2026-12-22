import { AuthUnavailable, HttpError, UpstreamUnavailable, redirect, sendError, sendJson, sendMessagePage } from '../http/errors.js';
import { capDrain, readBody } from '../http/http-util.js';
import { parseConfirmBody, parseTaskNoteBody, parseTimezoneBody, shapeConfirmResult, shapePlan, shapeTaskNoteResult, shapeTimezoneResult } from './plan.js';
import { CONFIRM_ERRORS, PLAN_ERRORS, TASK_NOTE_ERRORS, TIMEZONE_ERRORS, classifyJson } from '../upstream/upstream.js';
import { UUID_RE, normalizeUuid } from '../http/validate.js';

const DRAIN_CAP_SMALL = 1024 * 1024;
const SMALL_JSON_BYTES = 1024; // «Стоп», подтверждение, часовой пояс
const TASK_NOTE_JSON_BYTES = 32 * 1024; // 2000 кодовых точек даже в виде экранированных суррогатных пар (12 байт) с запасом

export function createHandlers({ config, auth, upstream, streams, files, logger }) {
  /** Ранний отказ на запрос с телом: ответить сразу, остаток тела дочитать с пределом. */
  const early = (req, res, code, headers) => {
    sendError(res, code, headers);
    capDrain(req, req.method === 'POST' ? config.maxBodyBytes + DRAIN_CAP_SMALL : DRAIN_CAP_SMALL);
  };

  /**
   * Прочитать небольшое JSON-тело запроса (объект, не больше maxBytes, по умолчанию 1 КиБ). Неверный тип содержимого — 415,
   * больше предела — 413, не JSON или не объект — 400. Если ответ уже отправлен, возвращает null.
   */
  async function readJsonObject(req, res, maxBytes = SMALL_JSON_BYTES) {
    if (!/^application\/json\s*(;|$)/i.test(String(req.headers['content-type'] ?? ''))) {
      early(req, res, 'unsupported_media_type');
      return null;
    }
    let data;
    try {
      data = JSON.parse((await readBody(req, maxBytes)).toString('utf8'));
    } catch (err) {
      if (err instanceof HttpError) early(req, res, err.code);
      else sendError(res, 'bad_request');
      return null;
    }
    if (data === null || typeof data !== 'object' || Array.isArray(data)) {
      sendError(res, 'bad_request');
      return null;
    }
    return data;
  }

  /**
   * Вызвать llm-server и ответить клиенту. `shape` приводит успешное тело к публичному виду
   * (лишние поля отбрасываются; null — апстрим ответил не по контракту). `allow` — белый список
   * ошибок этого маршрута (по умолчанию общий, см. upstream.js).
   */
  async function callAndRespond(res, user, method, path, body, shape, { allow } = {}) {
    let r;
    try {
      r = await upstream.callJson(user, method, path, body);
    } catch (err) {
      if (!(err instanceof UpstreamUnavailable)) throw err;
      logger.warn('upstream unavailable', { reason: err.message, path: path.split('?')[0] });
      return sendError(res, 'service_unavailable');
    }
    const out = classifyJson(r.status, r.text, { retryAfter: r.retryAfter, allow });
    if (out.status === 200) {
      const shaped = shape(out.body);
      if (!shaped) {
        logger.warn('upstream response rejected', { status: r.status, path: path.split('?')[0] });
        return sendError(res, 'upstream_error');
      }
      return sendJson(res, 200, shaped);
    }
    if (out.bad) logger.warn('upstream response rejected', { status: r.status, path: path.split('?')[0] });
    return sendJson(res, out.status, out.body, out.headers);
  }

  return {
    // страницы
    async index({ req, res }) {
      // При недоступности внешней авторизации оставляем страницу входа доступной.
      let user = null;
      try {
        user = await auth.authenticate(req);
      } catch (err) {
        if (!(err instanceof AuthUnavailable)) throw err;
      }
      if (user) return redirect(res, '/main');
      if (!(await files.send(req, res, 'public', 'index.html'))) sendError(res, 'not_found');
    },

    async indexCss({ req, res }) {
      if (!(await files.send(req, res, 'public', 'index.css'))) sendError(res, 'not_found');
    },

    async main({ req, res }) {
      if (!(await files.send(req, res, 'protected', 'main.html'))) sendError(res, 'not_found');
    },

    mainHtmlRedirect({ res }) {
      redirect(res, '/main');
    },

    async appAsset({ req, res, rest }) {
      if (!(await files.send(req, res, 'protected', rest))) sendError(res, 'not_found');
    },

    favicon({ res }) {
      res.writeHead(204, { 'Cache-Control': 'public, max-age=86400' });
      res.end();
    },

    healthz({ res }) {
      sendJson(res, 200, { ok: true });
    },

    login(ctx) {
      auth.handleLogin(ctx.req, ctx.res, ctx.url);
    },

    logout(ctx) {
      auth.handleLogout(ctx.req, ctx.res, ctx.url);
    },

    // API
    session({ res, user }) {
      sendJson(res, 200, { email: user.email, logout_url: auth.logoutUrl(), limits: config.limitsInfo });
    },

    async postMessage({ req, res, user }) {
      const contentType = String(req.headers['content-type'] ?? '');
      if (!/^multipart\/form-data\s*;/i.test(contentType) || !/boundary=/i.test(contentType) || contentType.length > 300) {
        return early(req, res, 'unsupported_media_type');
      }
      const lengthRaw = req.headers['content-length'];
      if (lengthRaw === undefined || !/^\d{1,12}$/.test(lengthRaw)) return early(req, res, 'length_required');
      const length = Number(lengthRaw);
      if (length > config.maxBodyBytes) return early(req, res, 'payload_too_large');
      const clientMsgId = normalizeUuid(req.headers['x-client-msg-id']);
      if (!clientMsgId) return early(req, res, 'bad_request');
      return upstream.postMessage({ req, res, user, clientMsgId, contentType, length });
    },

    async stop({ req, res, user }) {
      const data = await readJsonObject(req, res);
      if (!data) return null;
      const turnId = normalizeUuid(data.turn_id);
      if (!turnId) return sendError(res, 'bad_request');
      return callAndRespond(res, user, 'POST', '/internal/chat/cancel', { turn_id: turnId }, (b) => (b.ok === true ? { ok: true } : null));
    },

    /** POST /api/chat/clear: очистить переписку с моделью (план остаётся). 409 — идёт ход. Тело — пустой JSON-объект. */
    async clear({ req, res, user }) {
      if (!(await readJsonObject(req, res))) return null;
      return callAndRespond(res, user, 'POST', '/internal/chat/clear', undefined, (b) => (b.ok === true ? { ok: true } : null));
    },

    // планировщик
    /** GET /api/plan: сохранённое состояние планировщика; 404 — планировщик выключен. */
    plan({ res, user }) {
      return callAndRespond(res, user, 'GET', '/internal/plan', undefined, shapePlan, { allow: PLAN_ERRORS });
    },

    /** POST /api/chat/confirm: ответ на запрос подтверждения. Итог сообщает событие confirm_end, не этот ответ. */
    async confirm({ req, res, user }) {
      const data = await readJsonObject(req, res);
      if (!data) return null;
      const body = parseConfirmBody(data);
      if (!body) return sendError(res, 'bad_request');
      return callAndRespond(res, user, 'POST', '/internal/chat/confirm', body, shapeConfirmResult, { allow: CONFIRM_ERRORS });
    },

    /** PUT /api/plan/timezone: часовой пояс браузера. Решает llm-server (409 — идёт ход, 422 — неизвестный пояс). */
    async putTimezone({ req, res, user }) {
      const data = await readJsonObject(req, res);
      if (!data) return null;
      const body = parseTimezoneBody(data);
      if (!body) return sendError(res, 'bad_request');
      return callAndRespond(res, user, 'PUT', '/internal/plan/timezone', body, shapeTimezoneResult, { allow: TIMEZONE_ERRORS });
    },

    /** PUT /api/plan/task-note: заметка к задаче. Решает llm-server (404 — задачи нет или она удалена, 422 — недопустимый текст). */
    async putTaskNote({ req, res, user }) {
      const data = await readJsonObject(req, res, TASK_NOTE_JSON_BYTES);
      if (!data) return null;
      const body = parseTaskNoteBody(data);
      if (!body) return sendError(res, 'bad_request');
      return callAndRespond(res, user, 'PUT', '/internal/plan/task-note', body, shapeTaskNoteResult, { allow: TASK_NOTE_ERRORS });
    },

    async history({ res, url, user }) {
      const before = url.searchParams.getAll('before');
      const limit = url.searchParams.getAll('limit');
      if (before.length !== 1 || !/^\d{1,18}$/.test(before[0])) return sendError(res, 'bad_request');
      if (limit.length > 1 || (limit.length === 1 && (!/^\d{1,3}$/.test(limit[0]) || Number(limit[0]) < 1 || Number(limit[0]) > 100))) {
        return sendError(res, 'bad_request');
      }
      const query = `before=${before[0]}${limit.length ? `&limit=${Number(limit[0])}` : ''}`;
      return callAndRespond(res, user, 'GET', `/internal/chat/history?${query}`, undefined, (b) =>
        Array.isArray(b.messages) && typeof b.has_more === 'boolean' ? { messages: b.messages, has_more: b.has_more } : null,
      );
    },

    async attachment({ res, rest, user }) {
      if (!UUID_RE.test(rest)) return sendError(res, 'not_found');
      return upstream.proxyAttachment(user, rest, res);
    },

    events(ctx) {
      return streams.open(ctx);
    },
  };
}

/** Страницы-сообщения для сбоев доступа к /main. */
export function authUnavailablePage(res) {
  sendMessagePage(res, 503, 'Сервис авторизации недоступен', 'Не удалось проверить вход. Попробуйте обновить страницу через минуту.');
}
