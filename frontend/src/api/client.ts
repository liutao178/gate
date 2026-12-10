import axios, { type AxiosInstance } from "axios";

export type Venue = "gate" | "gold";

let _venue: Venue = "gate";
let _client: AxiosInstance = axios.create({ baseURL: "/", timeout: 30000 });

export function getVenue(): Venue {
  return _venue;
}

/** Switch API base: Gate → `/` (proxy :8000), Gold → `/gold-api` (proxy :8001). */
export function setApiVenue(venue: Venue) {
  _venue = venue;
  _client = axios.create({
    baseURL: venue === "gold" ? "/gold-api" : "/",
    timeout: 30000,
  });
}

export const api = {
  get: (...args: Parameters<AxiosInstance["get"]>) => _client.get(...args),
  post: (...args: Parameters<AxiosInstance["post"]>) => _client.post(...args),
  put: (...args: Parameters<AxiosInstance["put"]>) => _client.put(...args),
  delete: (...args: Parameters<AxiosInstance["delete"]>) => _client.delete(...args),
};

export async function getOverview() {
  const { data } = await api.get("/api/trading/overview");
  return data.data;
}

export async function getKlines(symbol: string, timeframe: string, withMarkers = true) {
  const { data } = await api.get("/api/trading/klines", {
    params: { symbol, timeframe, with_markers: withMarkers },
  });
  return data.data;
}

export async function getOrders(params: Record<string, unknown> = {}) {
  const { data } = await api.get("/api/trading/orders", { params });
  return data.data;
}

export async function getPositions(params: Record<string, unknown> = {}) {
  const { data } = await api.get("/api/trading/positions", { params });
  return data.data;
}

export async function getAuditLogs(params: Record<string, unknown> = {}) {
  const { data } = await api.get("/api/trading/audit-logs", { params });
  return data.data;
}

export async function getReconcileRuns(params: Record<string, unknown> = {}) {
  const { data } = await api.get("/api/trading/reconcile-runs", { params });
  return data.data;
}

export async function getAlerts(params: Record<string, unknown> = {}) {
  const { data } = await api.get("/api/trading/alerts", { params });
  return data.data;
}

export async function closePosition(id: number) {
  const { data } = await api.post(`/api/trading/positions/${id}/close`);
  return data;
}

export async function setKillSwitch(enabled: boolean) {
  const { data } = await api.post("/api/trading/kill-switch", { enabled });
  return data;
}

export async function listStrategies() {
  const { data } = await api.get("/api/strategies");
  return data.data as any[];
}

export async function createStrategy(body: Record<string, unknown>) {
  const { data } = await api.post("/api/strategies", body);
  return data.data;
}

export async function updateStrategy(id: number, body: Record<string, unknown>) {
  const { data } = await api.put(`/api/strategies/${id}`, body);
  return data.data;
}

export async function deleteStrategy(id: number) {
  const { data } = await api.delete(`/api/strategies/${id}`);
  return data;
}

export async function toggleStrategy(id: number) {
  const { data } = await api.post(`/api/strategies/${id}/toggle`);
  return data.data;
}

export async function importStrategiesFromGate(body: Record<string, unknown> = {}) {
  const { data } = await api.post("/api/strategies/import-from-gate", body);
  return data;
}

export async function listGateTemplates() {
  const { data } = await api.get("/api/strategies/gate-templates");
  return data.data as any[];
}

export async function runOnce(id: number) {
  const { data } = await api.post(`/api/strategies/${id}/run-once`);
  return data.data;
}

export async function getRun(runId: string) {
  const { data } = await api.get(`/api/runs/${runId}`);
  return data.data;
}

export async function getSettings() {
  const { data } = await api.get("/api/settings");
  return data.data;
}

export async function putSettings(body: Record<string, unknown>) {
  const { data } = await api.put("/api/settings", body);
  return data;
}

export async function testOpenAI() {
  const { data } = await api.post("/api/settings/test-openai");
  return data;
}

export async function testGate() {
  const { data } = await api.post("/api/settings/test-gate");
  return data;
}

export async function testMt5() {
  const { data } = await api.post("/api/settings/test-mt5");
  return data;
}

export async function getReady() {
  const { data } = await api.get("/health/ready");
  return data;
}

export type SnapshotPayload = { overview: any; ready: any };

/**
 * Live dashboard feed over Server-Sent Events.
 *
 * Only the Gate backend exposes `GET /api/stream`; the Gold backend (:8001) does not, so
 * callers must keep polling while the gold venue is selected. Returns an unsubscribe fn.
 */
export function subscribeSnapshot(
  onSnapshot: (payload: SnapshotPayload) => void,
  onError?: (message: string) => void,
): () => void {
  if (_venue !== "gate") return () => {};

  const es = new EventSource("/api/stream");

  const handleSnapshot = (ev: MessageEvent) => {
    try {
      const parsed = JSON.parse(ev.data);
      if (parsed?.overview) onSnapshot(parsed as SnapshotPayload);
    } catch (err) {
      onError?.(String(err));
    }
  };

  // A server-sent `event: error` frame arrives as a MessageEvent with data; a transport
  // failure arrives as a plain Event. Only the former is worth surfacing — EventSource
  // reconnects on its own for the latter.
  const handleError = (ev: Event) => {
    if (ev instanceof MessageEvent && ev.data) onError?.(String(ev.data));
  };

  es.addEventListener("snapshot", handleSnapshot as EventListener);
  es.addEventListener("error", handleError);

  return () => {
    es.removeEventListener("snapshot", handleSnapshot as EventListener);
    es.removeEventListener("error", handleError);
    es.close();
  };
}

export async function runBacktest(strategyId: number, body: Record<string, unknown> = {}) {
  const { data } = await api.post(`/api/strategies/${strategyId}/backtest`, body);
  return data;
}

export async function getStrategyMetrics(strategyId: number) {
  const { data } = await api.get(`/api/strategies/${strategyId}/metrics`);
  return data.data;
}

export async function getAutoSizeChecklist() {
  const { data } = await api.get("/api/trading/auto-size-checklist");
  return data.data;
}

export async function probeAutoSize(body: Record<string, unknown> = {}) {
  const { data } = await api.post("/api/trading/auto-size-probe", body);
  return data;
}

export async function getNewsState() {
  const { data } = await api.get("/api/news/state");
  return data.data;
}

export async function getNewsCalendar(params: Record<string, unknown> = {}) {
  const { data } = await api.get("/api/news/calendar", { params });
  return data.data;
}

export async function getWeekSummary() {
  const { data } = await api.get("/api/news/week-summary");
  return data.data;
}

export async function getNewsFeed(params: Record<string, unknown> = {}) {
  const { data } = await api.get("/api/news/feed", { params });
  return data.data;
}

export async function getNewsConfirm() {
  const { data } = await api.get("/api/news/confirm");
  return data.data;
}

export async function getNewsWindows() {
  const { data } = await api.get("/api/news/windows/active");
  return data.data;
}

export async function getNewsTrust() {
  const { data } = await api.get("/api/news/trust");
  return data.data;
}

let _manualToken: string | null = null;

export function getManualToken(): string | null {
  return _manualToken;
}

export async function getNewsSettings() {
  const { data } = await api.get("/api/news/settings");
  if (data?.data?.manual_token) {
    _manualToken = String(data.data.manual_token);
  }
  return data.data;
}

export async function putNewsSettings(body: Record<string, unknown>) {
  const { data } = await api.put("/api/news/settings", body);
  return data.data;
}

export async function createNewsEvent(body: Record<string, unknown>) {
  const { data } = await api.post("/api/news/events", body);
  return data;
}

export async function releaseNewsWindow(windowId: string, reason: string) {
  const { data } = await api.post(`/api/news/windows/${encodeURIComponent(windowId)}/release`, { reason });
  return data;
}

export async function seedNewsTemplates() {
  const { data } = await api.post("/api/news/calendar/seed-templates");
  return data.data;
}

export async function ingestNews(body: Record<string, unknown>) {
  if (!_manualToken) {
    await getNewsSettings();
  }
  if (!_manualToken) {
    const { data: rotated } = await api.post("/api/news/settings/manual-token/rotate");
    _manualToken = rotated?.data?.manual_token || null;
  }
  const { data } = await api.post("/api/news/feed/manual", body, {
    headers: _manualToken ? { "X-NewsIntel-Local-Token": _manualToken } : {},
  });
  return data.data;
}

export async function rotateWebhookSecret() {
  const { data } = await api.post("/api/news/settings/webhook-secret/rotate");
  return data.data;
}

export async function rotateManualToken() {
  const { data } = await api.post("/api/news/settings/manual-token/rotate");
  if (data?.data?.manual_token) {
    _manualToken = String(data.data.manual_token);
  }
  return data.data;
}

export async function getNewsReviewQueue() {
  const { data } = await api.get("/api/news/review-queue");
  return data.data;
}

export async function decideNewsReview(id: number, status: string) {
  const { data } = await api.post(`/api/news/review-queue/${id}`, { status });
  return data.data;
}
