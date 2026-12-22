export const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;

/** Идентификатор пользователя, который шлюз кладёт в X-User-Id. */
export const USER_ID_RE = /^[A-Za-z0-9._:@-]{1,128}$/;

/** UUID в нижнем регистре или null. Верхний регистр принимается и приводится к нижнему. */
export function normalizeUuid(value) {
  if (typeof value !== 'string') return null;
  const s = value.toLowerCase();
  return UUID_RE.test(s) ? s : null;
}
