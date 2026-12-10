import { createContext, useContext } from "react";

/**
 * The single live dashboard snapshot.
 *
 * It used to be fetched twice — once by the App shell and once by the Dashboard page — each
 * on its own 5 s interval. Now the shell owns one feed (SSE on the Gate venue, polling on
 * Gold) and pages read from here.
 */
export type SnapshotState = {
  overview: any;
  ready: any;
  /** Push a fresh snapshot right away (e.g. after closing a position). */
  refresh: () => void;
};

export const SnapshotContext = createContext<SnapshotState>({
  overview: null,
  ready: null,
  refresh: () => {},
});

export function useSnapshot(): SnapshotState {
  return useContext(SnapshotContext);
}
