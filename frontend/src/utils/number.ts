/**
 * 数值展示：交易所回来的价格是字符串，带浮点噪声（`89618.161200000002`）或定长 12 位小数
 * （`100000.000000000000`）。直接铺到界面上既读不动也对不齐，这里统一裁成最短可信形式。
 */

/** 价格 / 数量：最多 `digits` 位小数，去掉尾随 0；空值给 "—"。 */
export function fmtPrice(v: unknown, digits = 8): string {
  if (v == null || v === "") return "—";
  const n = typeof v === "number" ? v : Number(v);
  // 非数值字符串（如 "N/A"）原样返回，不要吞成 "—" —— 排查时需要看到原文。
  if (!Number.isFinite(n)) return typeof v === "string" ? v : "—";
  const s = n.toFixed(digits).replace(/\.?0+$/, "");
  return s === "" || s === "-0" ? "0" : s;
}

/**
 * 概览 / 指标用：按量级挑小数位。
 *
 * `3807.20412016` 在摘要里只是噪声，但 `0.0001234` 又必须给足精度。
 * 账本类表格仍用 `fmtPrice` 的固定位数，两端互不影响。
 */
export function fmtPriceAuto(v: unknown): string {
  if (v == null || v === "") return "—";
  const n = typeof v === "number" ? v : Number(v);
  if (!Number.isFinite(n)) return fmtPrice(v);
  const abs = Math.abs(n);
  const digits = abs >= 1000 ? 2 : abs >= 1 ? 4 : 8;
  return fmtPrice(n, digits);
}

/** 百分比：带符号，用于涨跌幅这类"正负都要看"的数值。 */
export function fmtPct(v: unknown, digits = 2): string {
  const n = typeof v === "number" ? v : Number(v);
  if (!Number.isFinite(n)) return "—";
  return `${n >= 0 ? "+" : ""}${n.toFixed(digits)}%`;
}
