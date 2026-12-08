import { createContext, useCallback, useContext, useMemo, useState, type ReactNode } from "react";
import { setApiVenue } from "../api/client";

export type Venue = "gate" | "gold";

type VenueContextValue = {
  venue: Venue;
  setVenue: (v: Venue) => void;
  apiBase: string;
  label: string;
};

const STORAGE_KEY = "gate-boot.venue";

const VenueContext = createContext<VenueContextValue | null>(null);

function readInitial(): Venue {
  try {
    const v = localStorage.getItem(STORAGE_KEY);
    if (v === "gold" || v === "gate") return v;
  } catch {
    /* ignore */
  }
  return "gate";
}

export function VenueProvider({ children }: { children: ReactNode }) {
  const [venue, setVenueState] = useState<Venue>(() => {
    const initial = readInitial();
    // Sync before any child effect fetches — avoids Gate ids on Gold API.
    setApiVenue(initial);
    return initial;
  });

  const setVenue = useCallback((v: Venue) => {
    setApiVenue(v);
    setVenueState(v);
    try {
      localStorage.setItem(STORAGE_KEY, v);
    } catch {
      /* ignore */
    }
  }, []);

  const value = useMemo<VenueContextValue>(
    () => ({
      venue,
      setVenue,
      apiBase: venue === "gold" ? "/gold-api" : "/",
      label: venue === "gold" ? "黄金 (DLSM)" : "Gate",
    }),
    [venue, setVenue],
  );

  return <VenueContext.Provider value={value}>{children}</VenueContext.Provider>;
}

export function useVenue() {
  const ctx = useContext(VenueContext);
  if (!ctx) throw new Error("useVenue must be used within VenueProvider");
  return ctx;
}
