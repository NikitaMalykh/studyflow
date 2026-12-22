export function buildRoutes(h) {
  const GET = ['GET', 'HEAD'];
  return [
    { methods: GET, path: '/', access: 'public', kind: 'page', handler: h.index },
    { methods: GET, path: '/index.css', access: 'public', kind: 'asset', handler: h.indexCss },
    { methods: GET, path: '/favicon.ico', access: 'public', kind: 'asset', handler: h.favicon },
    { methods: GET, path: '/healthz', access: 'public', kind: 'asset', handler: h.healthz },
    { methods: ['GET'], path: '/login', access: 'public', kind: 'page', handler: h.login },
    { methods: ['GET'], path: '/logout', access: 'public', kind: 'page', handler: h.logout },
    { methods: GET, path: '/main', access: 'session', kind: 'page', handler: h.main },
    { methods: GET, path: '/main.html', access: 'public', kind: 'page', handler: h.mainHtmlRedirect },
    { methods: GET, prefix: '/app/', access: 'session', kind: 'asset', handler: h.appAsset },

    { methods: ['GET'], path: '/api/session', access: 'session', kind: 'api', bucket: 'api', handler: h.session },
    { methods: ['POST'], path: '/api/chat/messages', access: 'session', kind: 'api', bucket: 'message', handler: h.postMessage },
    { methods: ['POST'], path: '/api/chat/stop', access: 'session', kind: 'api', bucket: 'api', handler: h.stop },
    { methods: ['POST'], path: '/api/chat/clear', access: 'session', kind: 'api', bucket: 'api', handler: h.clear },
    { methods: ['GET'], path: '/api/chat/events', access: 'session', kind: 'api', bucket: 'api', handler: h.events },
    { methods: ['GET'], path: '/api/chat/history', access: 'session', kind: 'api', bucket: 'api', handler: h.history },
    { methods: ['GET'], prefix: '/api/chat/attachments/', access: 'session', kind: 'api', bucket: 'attachment', handler: h.attachment },

    // Планировщик: общий класс лимита `api`.
    { methods: ['GET'], path: '/api/plan', access: 'session', kind: 'api', bucket: 'api', handler: h.plan },
    { methods: ['POST'], path: '/api/chat/confirm', access: 'session', kind: 'api', bucket: 'api', handler: h.confirm },
    { methods: ['PUT'], path: '/api/plan/timezone', access: 'session', kind: 'api', bucket: 'api', handler: h.putTimezone },
    { methods: ['PUT'], path: '/api/plan/task-note', access: 'session', kind: 'api', bucket: 'api', handler: h.putTaskNote },
  ];
}

/** Найти маршрут по методу и пути. Возвращает { route, rest } или null. */
export function matchRoute(routes, method, pathname) {
  for (const route of routes) {
    if (!route.methods.includes(method)) continue;
    if (route.path !== undefined) {
      if (route.path === pathname) return { route, rest: '' };
    } else if (pathname.startsWith(route.prefix) && pathname.length > route.prefix.length) {
      return { route, rest: pathname.slice(route.prefix.length) };
    }
  }
  return null;
}
