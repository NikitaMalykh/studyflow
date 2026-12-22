/** Все значения cookie с указанным именем, в порядке появления в заголовке. */
export function cookieValues(header, name) {
  if (typeof header !== 'string' || header === '') return [];
  const values = [];
  for (const part of header.split(';')) {
    const i = part.indexOf('=');
    if (i <= 0) continue;
    if (part.slice(0, i).trim() === name) values.push(part.slice(i + 1).trim());
  }
  return values;
}

/** Первое значение cookie `name`, подходящее под `format`; иначе null. */
export function cookieValue(header, name, format) {
  for (const value of cookieValues(header, name)) {
    if (format.test(value)) return value;
  }
  return null;
}
