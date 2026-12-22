import { HttpError } from './errors.js';

export const noop = () => {};

/** После раннего ответа дочитываем тело с ограничением объёма. Иначе nginx может заменить ошибку на 502 при сбросе соединения. */
export function capDrain(req, cap) {
  if (req.complete || req.destroyed) return;
  let seen = 0;
  req.on('data', (chunk) => {
    seen += chunk.length;
    if (seen > cap) req.destroy();
  });
  req.on('error', noop);
}

/** Прочитать тело целиком, не более limit байт; иначе HttpError('payload_too_large'). */
export function readBody(req, limit) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let size = 0;
    let settled = false;
    const settle = (fn, value) => {
      if (settled) return;
      settled = true;
      req.off('data', onData);
      req.off('end', onEnd);
      req.off('error', onError);
      req.off('close', onClose);
      fn(value);
    };
    const onData = (chunk) => {
      size += chunk.length;
      if (size > limit) settle(reject, new HttpError('payload_too_large'));
      else chunks.push(chunk);
    };
    const onEnd = () => settle(resolve, Buffer.concat(chunks));
    const onError = (err) => settle(reject, err);
    const onClose = () => settle(reject, new Error('request aborted'));
    req.on('data', onData);
    req.on('end', onEnd);
    req.on('error', onError);
    req.on('close', onClose);
  });
}

/** Собрать читаемый поток в строку UTF-8, не более limit байт (иначе ошибка и обрыв потока). */
export function collectText(stream, limit) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let size = 0;
    let settled = false;
    const settle = (fn, value) => {
      if (settled) return;
      settled = true;
      fn(value);
    };
    stream.on('data', (chunk) => {
      size += chunk.length;
      if (size > limit) {
        settle(reject, new Error('response too large'));
        stream.destroy();
      } else {
        chunks.push(chunk);
      }
    });
    stream.on('end', () => settle(resolve, Buffer.concat(chunks).toString('utf8')));
    stream.on('error', (err) => settle(reject, err));
    stream.on('close', () => settle(reject, new Error('response aborted')));
  });
}
