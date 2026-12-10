import { useCallback, useMemo, useState, type ReactNode } from "react";
import { setApiVenue } from "../api/client";
import {
  VENUE_STORAGE_KEY,
  VenueContext,
  readInitialVenue,
  type Venue,
  type VenueContextValue,
} from "./useVenue";

/**
 * Only the provider lives here — the context object and `useVenue` are in `./useVenue`.
 * Keeping components and hooks in one module disables fast refresh for the whole file.
 */
export function VenueProvider({ children }: { children: ReactNode }) {
  const [venue, setVenueState] = useState<Venue>(() => {
    const initial = readInitialVenue();
    // Sync before any child effect fetches — avoids Gate ids on Gold API.
    setApiVenue(initial);
    return initial;
  });

  const setVenue = useCallback((v: Venue) => {
    setApiVenue(v);
    setVenueState(v);
    try {
      localStorage.setItem(VENUE_STORAGE_KEY, v);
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
