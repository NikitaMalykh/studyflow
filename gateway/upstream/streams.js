import { HttpError, sendError, sendJson } from '../http/errors.js';
import { collectText, noop } from '../http/http-util.js';
import { classifyJson } from './upstream.js';

export function createStreamHub({ config, upstream, logger, reauth }) {
  const active = new Set();

  function closeHandle(h, reason) {
    if (h.closed) return;
    h.closed = true;
    clearTimeout(h.timer);
    active.delete(h);
    try {
      h.upReq?.destroy();
    } catch {
      /* уже закрыт */
    }
    if (h.res.headersSent && !h.res.writableEnded) h.res.end();
    logger.info('stream closed', { reason, ms: Date.now() - h.started, user: h.user.id });
  }

  /** Перепроверка сессии по таймеру. Недоступность сервиса авторизации стрим не рвёт. */
  function scheduleRecheck(h, req) {
    h.timer = setTimeout(async () => {
      if (h.closed) return;
      let user;
      try {
        user = await reauth(req);
      } catch (err) {
        logger.warn('session recheck failed', { reason: err?.message });
        if (!h.closed) scheduleRecheck(h, req);
        return;
      }
      if (h.closed) return;
      if (!user || user.id !== h.user.id) {
        closeHandle(h, 'session_ended');
        return;
      }
      scheduleRecheck(h, req);
    }, config.sessionRecheckMs);
    h.timer.unref?.();
  }

  /** Обработчик маршрута GET /api/chat/events. Промис завершается, когда стрим установлен или отклонён. */
  async function open({ req, res, user }) {
    if (active.size >= config.maxStreams) throw new HttpError('busy');
    const h = { res, user, started: Date.now(), upReq: null, timer: null, closed: false };
    active.add(h);
    res.on('error', noop);
    res.on('close', () => closeHandle(h, 'client_closed'));

    await new Promise((resolve) => {
      const upReq = upstream.request(user, {
        method: 'GET',
        path: '/internal/chat/events',
        headers: { accept: 'text/event-stream' },
      });
      h.upReq = upReq;
      upReq.setTimeout(config.eventsHeadersTimeoutMs, () => upReq.destroy(new Error('headers timeout')));

      upReq.on('error', (err) => {
        if (!res.headersSent && !h.closed) {
          logger.warn('events upstream failed', { reason: err.code || err.message });
          sendError(res, 'service_unavailable');
        }
        closeHandle(h, 'upstream_error');
        resolve();
      });

      upReq.on('response', (up) => {
        upReq.setTimeout(0); // дальше стрим живёт долго; тишину гасит пульс llm-server
        const type = String(up.headers['content-type'] ?? '').split(';')[0].trim().toLowerCase();
        if (up.statusCode !== 200 || type !== 'text/event-stream') {
          collectText(up, 64 * 1024)
            .then(
              (text) => {
                const out = classifyJson(up.statusCode, text, { success: [] });
                sendJson(res, out.status, out.body, out.headers);
              },
              () => sendError(res, 'upstream_error'),
            )
            .finally(() => {
              closeHandle(h, 'upstream_status');
              resolve();
            });
          return;
        }
        if (h.closed) {
          up.resume();
          return resolve();
        }
        res.writeHead(200, {
          'Content-Type': 'text/event-stream; charset=utf-8',
          'Cache-Control': 'no-store, no-transform',
          'X-Accel-Buffering': 'no',
        });
        res.flushHeaders();
        res.socket?.setNoDelay(true);
        up.on('error', () => closeHandle(h, 'upstream_error'));
        up.on('close', () => closeHandle(h, 'upstream_closed'));
        up.pipe(res);
        scheduleRecheck(h, req);
        return resolve();
      });
      upReq.end();
    });
  }

  /** Штатная остановка: завершить все стримы (клиенты переподключатся к новому экземпляру). */
  function closeAll() {
    for (const h of [...active]) closeHandle(h, 'shutdown');
  }

  return { open, closeAll, get size() { return active.size; } };
}
