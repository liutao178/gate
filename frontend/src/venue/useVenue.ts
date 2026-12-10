import { createContext, useContext } from "react";

/**
 * 通道状态：Gate（crypto）与黄金（MT5 / DLSM）。
 *
 * 上下文对象与 `useVenue` 单独放在这个 .ts 文件里，只因为 `VenueContext.tsx` 要能只导出组件——
 * 同一个文件里既导出组件又导出 hook 会让 fast refresh 整体失效（eslint react-refresh）。
 * 对调用方没有区别：`useVenue` 仍然从 `../venue/useVenue` 取。
 */

export type Venue = "gate" | "gold";

export type VenueContextValue = {
  venue: Venue;
  setVenue: (v: Venue) => void;
  apiBase: string;
  label: string;
};

export const VENUE_STORAGE_KEY = "gate-boot.venue";

/** 由 `VenueProvider` 提供，`useVenue` 消费。null 表示没套 Provider。 */
export const VenueContext = createContext<VenueContextValue | null>(null);

/** 刷新后要回到上次选的通道；localStorage 不可用（隐私模式）时退回 Gate。 */
export function readInitialVenue(): Venue {
  try {
    const v = localStorage.getItem(VENUE_STORAGE_KEY);
    if (v === "gold" || v === "gate") return v;
  } catch {
    /* ignore */
  }
  return "gate";
}

export function useVenue(): VenueContextValue {
  const ctx = useContext(VenueContext);
  if (!ctx) throw new Error("useVenue must be used within VenueProvider");
  return ctx;
}
