/** Format API timestamps for table display. Empty / invalid → "-". */

function pad(n: number) {
  return String(n).padStart(2, "0");
}

/** Naive ISO datetimes from the API are treated as UTC. */
function toDate(value: unknown): Date | null {
  if (value == null || value === "") return null;
  if (value instanceof Date) {
    return Number.isNaN(value.getTime()) ? null : value;
  }
  let s = String(value).trim();
  if (/^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}/.test(s) && !/[zZ]|[+-]\d{2}:?\d{2}$/.test(s)) {
    s = s.replace(" ", "T");
    if (!s.endsWith("Z")) s += "Z";
  }
  const d = new Date(s);
  return Number.isNaN(d.getTime()) ? null : d;
}

function formatParts(
  y: number,
  m: number,
  d: number,
  h: number,
  min: number,
  s: number,
) {
  return `${y}-${pad(m)}-${pad(d)} ${pad(h)}:${pad(min)}:${pad(s)}`;
}

/** Local time: YYYY-MM-DD HH:mm:ss */
export function formatDateTime(value: unknown): string {
  const d = toDate(value);
  if (!d) return "-";
  return formatParts(
    d.getFullYear(),
    d.getMonth() + 1,
    d.getDate(),
    d.getHours(),
    d.getMinutes(),
    d.getSeconds(),
  );
}

/** UTC: YYYY-MM-DD HH:mm:ss */
export function formatDateTimeUtc(value: unknown): string {
  const d = toDate(value);
  if (!d) return "-";
  return formatParts(
    d.getUTCFullYear(),
    d.getUTCMonth() + 1,
    d.getUTCDate(),
    d.getUTCHours(),
    d.getUTCMinutes(),
    d.getUTCSeconds(),
  );
}
