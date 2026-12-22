import http from 'node:http';
import { createAuth } from '../auth/index.js';
import { AuthUnavailable, HttpError, redirect, sendError } from '../http/errors.js';
import { createFiles } from '../routes/files.js';
import { authUnavailablePage, createHandlers } from '../routes/handlers.js';
import { capDrain, noop } from '../http/http-util.js';
import { createLogger } from './log.js';
import { createLimiter } from '../security/ratelimit.js';
import { buildRoutes, matchRoute } from '../routes/router.js';
import { applyBaseHeaders, checkMutation, checkRead, clientIp } from '../security/security.js';
import { createStreamHub } from '../upstream/streams.js';
import { createUpstream } from '../upstream/upstream.js';

const DRAIN_CAP = 1024 * 1024;

export function createApp(config, deps = {}) {
  const logger = deps.logger ?? createLogger({ level: config.logLevel });
  const auth = deps.auth ?? createAuth(config, { logger });
  const upstream = deps.upstream ?? createUpstream(config, logger);
  const limiter = deps.limiter ?? createLimiter(config.rate);
  const files = createFiles(config);
  const streams = createStreamHub({ config, upstream, logger, reauth: (req) => auth.authenticate(req) });
  const handlers = createHandlers({ config, auth, upstream, streams, files, logger });
  const routes = buildRoutes(handlers);

  /** Отказ на запрос; если у запроса может быть тело — остаток дочитывается с пределом. */
  function reject(req, res, code, headers) {
    sendError(res, code, headers);
    if (req.method !== 'GET' && req.method !== 'HEAD') capDrain(req, DRAIN_CAP);
  }

  async function dispatch(req, res) {
    applyBaseHeaders(res, config);
    res.on('error', noop);

    let url;
    try {
      if (!req.url.startsWith('/')) throw new Error('not origin-form');
      url = new URL(req.url, 'http://gateway.invalid');
    } catch {
      return reject(req, res, 'bad_request');
    }
    let pathname = url.pathname;
    if (pathname.length > 1 && pathname.endsWith('/') && !pathname.startsWith('/app/') && !pathname.startsWith('/api/')) {
      pathname = pathname.slice(0, -1);
    }

    const match = matchRoute(routes, req.method, pathname);
    if (!match) {
      if ((req.method === 'GET' || req.method === 'HEAD') && !pathname.startsWith('/api/')) return redirect(res, '/');
      return reject(req, res, 'not_found');
    }
    const { route, rest } = match;
    const mutating = req.method !== 'GET' && req.method !== 'HEAD';

    if (route.kind === 'api' && !(mutating ? checkMutation(req, config) : checkRead(req))) {
      return reject(req, res, 'forbidden');
    }

    let user = null;
    if (route.access === 'session') {
      const page = route.kind === 'page';
      try {
        user = await auth.authenticate(req);
      } catch (err) {
        if (!(err instanceof AuthUnavailable)) throw err;
        if (page) return authUnavailablePage(res);
        return reject(req, res, 'auth_unavailable');
      }
      if (!user) return page ? redirect(res, '/') : reject(req, res, 'unauthorized');
      if (route.bucket) {
        const taken = limiter.take(route.bucket, user.id);
        if (!taken.ok) return reject(req, res, 'rate_limited', { 'Retry-After': String(taken.retryAfter) });
      }
    }

    return route.handler({ req, res, url, pathname, rest, user, route });
  }

  function onRequest(req, res) {
    const started = process.hrtime.bigint();
    res.on('close', () => {
      logger.info('request', {
        method: req.method,
        path: (req.url ?? '').split('?')[0].slice(0, 200),
        status: res.statusCode,
        ms: Number((process.hrtime.bigint() - started) / 1_000_000n),
        ip: clientIp(req, config),
      });
    });
    dispatch(req, res).catch((err) => {
      if (err instanceof HttpError) return reject(req, res, err.code, err.headers ?? undefined);
      logger.error('unhandled error', { name: err?.name, message: err?.message, stack: err?.stack });
      if (res.headersSent) return res.destroy();
      return reject(req, res, 'internal');
    });
  }

  const server = http.createServer(onRequest);
  server.keepAliveTimeout = 65_000; // больше, чем у nginx к апстриму, иначе редкие 502
  server.headersTimeout = 66_000;
  server.requestTimeout = config.requestTimeoutMs;
  server.on('clientError', (err, socket) => {
    if (socket.writable) socket.end('HTTP/1.1 400 Bad Request\r\nConnection: close\r\nContent-Length: 0\r\n\r\n');
    else socket.destroy();
  });

  let closing = null;

  return {
    server,
    config,
    streams,
    get port() {
      return server.address()?.port;
    },

    listen() {
      return new Promise((resolve, reject) => {
        server.once('error', reject);
        server.listen(config.port, config.host, () => {
          server.off('error', reject);
          resolve(server.address());
        });
      });
    },

    /** Штатная остановка: стримы завершаются сразу, остальным запросам даётся graceMs. */
    close({ graceMs = 5000 } = {}) {
      if (closing) return closing;
      closing = new Promise((resolve) => {
        let timer = null;
        server.close(() => {
          clearTimeout(timer);
          resolve();
        });
        streams.closeAll();
        server.closeIdleConnections();
        timer = setTimeout(() => server.closeAllConnections(), graceMs);
        timer.unref?.();
      });
      return closing;
    },
  };
}
