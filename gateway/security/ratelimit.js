export function createLimiter(rate, { now = () => Date.now() } = {}) {
  const maxKeys = rate.maxKeys ?? 10_000;
  const buckets = new Map(); // "класс:пользователь" -> { tokens, ts }

  /**
   * Взять один токен из корзины класса (`message` или `api`).
   * Возвращает { ok: true } или { ok: false, retryAfter } (секунды, целое, не меньше 1).
   */
  function take(cls, userId) {
    const spec = rate[cls];
    if (!spec) return { ok: true };
    const key = `${cls}:${userId}`;
    const t = now();
    const perMs = spec.perMinute / 60_000;
    let bucket = buckets.get(key);
    if (bucket) {
      bucket.tokens = Math.min(spec.capacity, bucket.tokens + (t - bucket.ts) * perMs);
      bucket.ts = t;
      buckets.delete(key); // переносим в конец порядка вставки
    } else {
      bucket = { tokens: spec.capacity, ts: t };
    }
    buckets.set(key, bucket);
    if (buckets.size > maxKeys) buckets.delete(buckets.keys().next().value);

    if (bucket.tokens >= 1) {
      bucket.tokens -= 1;
      return { ok: true };
    }
    return { ok: false, retryAfter: Math.max(1, Math.ceil((1 - bucket.tokens) / perMs / 1000)) };
  }

  return { take, get size() { return buckets.size; } };
}
