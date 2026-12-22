import fs from 'node:fs/promises';
import path from 'node:path';
import { CSP } from '../security/security.js';

const TYPES = {
  '.html': 'text/html; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.js': 'text/javascript; charset=utf-8',
  '.mjs': 'text/javascript; charset=utf-8',
  '.json': 'application/json; charset=utf-8',
  '.txt': 'text/plain; charset=utf-8',
  '.png': 'image/png',
  '.jpg': 'image/jpeg',
  '.jpeg': 'image/jpeg',
  '.webp': 'image/webp',
  '.ico': 'image/x-icon',
  '.woff2': 'font/woff2',
};

/** Найти файл по URL-пути относительно корня. Возвращает { file, size } или null. */
async function locate(root, relPath) {
  let decoded;
  try {
    decoded = decodeURIComponent(relPath);
  } catch {
    return null;
  }
  if (decoded.includes('\0') || decoded.includes('\\')) return null;
  const segments = decoded.split('/').filter((s) => s !== '');
  if (segments.length === 0) return null;
  if (segments.some((s) => s.startsWith('.'))) return null; // «.», «..», скрытые файлы
  try {
    const [realRoot, realFile] = await Promise.all([fs.realpath(root), fs.realpath(path.join(root, ...segments))]);
    if (!realFile.startsWith(realRoot + path.sep)) return null;
    const st = await fs.stat(realFile);
    return st.isFile() ? { file: realFile, size: st.size } : null;
  } catch {
    return null;
  }
}

export function createFiles(config) {
  /**
   * Отправить файл. true — отправлен; false — не найден (ответ формирует вызывающий).
   * HTML-страницы получают CSP.
   */
  async function send(req, res, rootName, relPath, { headers } = {}) {
    const found = await locate(config.staticRoots[rootName], relPath);
    if (!found) return false;
    let body;
    try {
      body = await fs.readFile(found.file);
    } catch {
      return false;
    }
    const type = TYPES[path.extname(found.file).toLowerCase()] ?? 'application/octet-stream';
    const out = { 'Content-Type': type, 'Content-Length': body.length, ...headers };
    if (type.startsWith('text/html')) out['Content-Security-Policy'] = CSP;
    res.writeHead(200, out);
    res.end(req.method === 'HEAD' ? undefined : body);
    return true;
  }

  return { send };
}
