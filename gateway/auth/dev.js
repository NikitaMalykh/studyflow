import { sendError } from '../http/errors.js';
import { cookieValue } from './cookies.js';

export const DEV_COOKIE = 'studyflow_dev';
const NAME_RE = /^[a-z0-9_-]{1,32}$/;

export function createDevAuth(config) {
  const secure = config.publicOrigin.startsWith('https://') ? '; Secure' : '';
  const cookie = (value, maxAge) => `${DEV_COOKIE}=${value}; Path=/; HttpOnly; SameSite=Lax${secure}; Max-Age=${maxAge}`;

  return {
    async authenticate(req) {
      const name = cookieValue(req.headers.cookie, DEV_COOKIE, NAME_RE);
      return name ? Object.freeze({ id: `dev:${name}`, email: `${name}@dev.local` }) : null;
    },

    logoutUrl: () => '/logout',

    handleLogin(req, res, url) {
      const name = url.searchParams.get('user') ?? 'tester';
      if (!NAME_RE.test(name)) return sendError(res, 'bad_request');
      res.writeHead(302, { Location: '/main', 'Set-Cookie': cookie(name, 86400), 'Content-Length': 0 });
      res.end();
    },

    handleLogout(req, res) {
      res.writeHead(302, { Location: '/', 'Set-Cookie': cookie('', 0), 'Content-Length': 0 });
      res.end();
    },
  };
}
