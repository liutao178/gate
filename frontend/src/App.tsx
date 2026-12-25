import { useCallback, useEffect, useState } from "react";
import { Layout, Menu, Segmented, Tag, Typography } from "antd";
import {
  DashboardOutlined,
  ExperimentOutlined,
  SettingOutlined,
  StockOutlined,
  FileSearchOutlined,
  AlertOutlined,
} from "@ant-design/icons";
import { BrowserRouter, Navigate, Route, Routes, useLocation, useNavigate } from "react-router-dom";
import Dashboard from "./pages/Dashboard";
import StrategyLab from "./pages/StrategyLab";
import StrategyManager from "./pages/StrategyManager";
import TradeLogs from "./pages/TradeLogs";
import SystemSettings from "./pages/SystemSettings";
import NewsIntelPage from "./pages/NewsIntel";
import KillSwitchButton from "./components/KillSwitchButton";
import { getOverview, getReady, subscribeSnapshot } from "./api/client";
import { SnapshotContext } from "./state/SnapshotContext";
import { VenueProvider } from "./venue/VenueContext";
import { useVenue, type Venue } from "./venue/useVenue";

const { Header, Sider, Content } = Layout;

function Shell() {
  const nav = useNavigate();
  const loc = useLocation();
  const { venue, setVenue, label } = useVenue();
  const [collapsed, setCollapsed] = useState(false);
  const [overview, setOverview] = useState<any>(null);
  const [ready, setReady] = useState<any>(null);

  useEffect(() => {
    setOverview(null);
    setReady(null);
  }, [venue]);

  const refresh = useCallback(() => {
    getOverview().then(setOverview).catch(console.error);
    getReady().then(setReady).catch(console.error);
  }, []);

  useEffect(() => {
    if (venue === "gold") {
      // The Gold backend has no /api/stream endpoint, so it keeps polling.
      let cancelled = false;
      const tick = async () => {
        // Gold has no /api/stream yet, so it polls — but there is no point polling a hidden tab.
        if (document.hidden) return;
        try {
          const [ov, rd] = await Promise.all([getOverview(), getReady()]);
          if (!cancelled) {
            setOverview(ov);
            setReady(rd);
          }
        } catch {
          /* backend may be starting */
        }
      };
      tick();
      const t = setInterval(tick, 5000);
      document.addEventListener("visibilitychange", tick);
      return () => {
        cancelled = true;
        clearInterval(t);
        document.removeEventListener("visibilitychange", tick);
      };
    }

    // Gate: one server-pushed stream. The browser reconnects on its own.
    return subscribeSnapshot(
      ({ overview: ov, ready: rd }) => {
        setOverview({ ...ov, snapshot_ts: ov.snapshot_ts ?? Date.now() / 1000 });
        setReady(rd);
      },
      (msg) => console.error("stream error:", msg),
    );
  }, [venue]);

  useEffect(() => {
    if (venue === "gold" && loc.pathname.startsWith("/news")) {
      nav("/", { replace: true });
    }
  }, [venue, loc.pathname, nav]);

  const selected = loc.pathname.startsWith("/strategies")
    ? "strategies"
    : loc.pathname.startsWith("/logs")
      ? "logs"
      : loc.pathname.startsWith("/settings")
        ? "settings"
        : loc.pathname.startsWith("/news")
          ? "news"
          : loc.pathname === "/lab" ? "lab" : "dashboard";

  const newsEnforce =
    overview?.news_intel?.enforce_risk ?? ready?.news_intel?.enforce_risk ?? true;
  const newsPhaseRaw = overview?.news_intel?.phase || ready?.news_intel?.phase || "IDLE";
  const newsPhase =
    newsEnforce === false && newsPhaseRaw !== "IDLE" ? "ALERT ONLY" : newsPhaseRaw;
  const newsTrust = overview?.news_intel?.data_trust || ready?.news_intel?.data_trust || "-";
  const newsColor =
    newsPhase === "IN_WINDOW" || newsPhase === "COOLDOWN"
      ? "red"
      : newsTrust === "STALE" || newsTrust === "UNAVAILABLE"
        ? "orange"
        : "default";

  const channelStatus =
    venue === "gold"
      ? overview?.mt5_status || overview?.gate_status || ready?.mt5?.status || "UNVERIFIED"
      : overview?.gate_status || ready?.gate?.status || "UNVERIFIED";

  // K-line warm-up: show why a running strategy is not firing yet, instead of silence.
  // `kline_progress` is {symbol:timeframe: {bars, needed, eta_min}} for RUNNING strategies.
  const klineProgress: Record<string, { bars?: number; needed?: number; eta_min?: number }> =
    overview?.channels?.kline_progress || {};
  const warmups = Object.entries(klineProgress)
    .filter(([, v]) => Number(v?.bars ?? 0) < Number(v?.needed ?? 40))
    .sort((a, b) => Number(b[1]?.eta_min ?? 0) - Number(a[1]?.eta_min ?? 0));
  // Feed health, spelled out: "Gate WS" used to be shown even after the feed had fallen back to
  // REST polling or gone stale, which hid the degradation entirely.
  const source = String(overview?.channels?.market_source || (overview?.mock_market ? "mock" : ""));
  // The gap used to be named after the socket. A single thinly-traded contract (SOL_USDT quotes
  // every ~15s on testnet) closed the gate for every symbol while the WS was healthy, so the
  // banner said "WS 无数据" and sent the operator to look at the wrong thing.
  const staleSymbols: string[] = (overview?.channels?.stale_symbols as string[]) || [];
  const sourceLabels: Record<string, [string, string]> = {
    mock: ["Mock", "default"],
    "gate-ws": ["Gate WS", "default"],
    "gate-rest": ["REST 兑底 · 禁开仓", "warning"],
    "gate-ws-stale": ["行情过期 · 禁开仓", "error"],
    "gate-rest-stale": ["REST 兑底 · 行情过期 · 禁开仓", "error"],
    "gate-ws-error": ["WS 不可用 · 禁开仓", "error"],
    "gate-ws-reconnect": ["WS 重连中", "warning"],
  };
  const [marketSourceBase, marketSourceColor] = sourceLabels[source] || [
    overview?.mock_market ? "Mock" : "Gate WS",
    "default",
  ];
  // Name the symbol when we know it; the label alone cannot tell "feed dead" from "SOL is quiet".
  const marketSourceLabel =
    staleSymbols.length > 0 && marketSourceBase.includes("禁开仓")
      ? `${marketSourceBase}（${staleSymbols.join("/")}）`
      : marketSourceBase;
  // `liq_maintenance_rate_assumed` is a static config while Gate charges a tiered rate. When the
  // exchange's real rate overtakes it, pre-open liquidation-distance estimates get optimistic.
  const rateAssumed = Number(overview?.channels?.liq_rate_assumed ?? 0);
  const rateObserved = Number(overview?.channels?.liq_rate_observed ?? 0);
  const rateAssumedLow = rateAssumed > 0 && rateObserved > rateAssumed * 1.1;
  // Ships ON (docs/Gate-v1.0.10 §2.5); off means CRITICAL/FLATTEN only raise a P0 alert.
  const autoReduce = Boolean(overview?.channels?.margin_auto_reduce);
  const backfill = overview?.channels?.kline_backfill || {};
  const backfillFailed = Array.isArray(backfill?.failed) ? backfill.failed.length : 0;

  const menuItems = [
    { key: "dashboard", icon: <DashboardOutlined />, label: "交易总览" },
    { key: "strategies", icon: <StockOutlined />, label: "策略管理" },
    ...(venue === "gate"
      ? [
          { key: "lab", icon: <ExperimentOutlined />, label: "策略实验室" },
          { key: "news", icon: <AlertOutlined />, label: "消息情报" },
        ]
      : []),
    { key: "logs", icon: <FileSearchOutlined />, label: "流水审计" },
    { key: "settings", icon: <SettingOutlined />, label: "系统设置" },
  ];

  return (
    <Layout style={{ minHeight: "100vh", background: "transparent" }}>
      <Sider collapsible collapsed={collapsed} onCollapse={setCollapsed} theme="dark"
        breakpoint={selected === "lab" ? "lg" : undefined} collapsedWidth={selected === "lab" ? 0 : 80}>
        {/* <div style={{ padding: 16, fontWeight: 700 }}>{venue === "gold" ? "Gold AI" : "Gate AI"}</div> */}
        <Menu
          theme="dark"
          mode="inline"
          selectedKeys={[selected]}
          onClick={({ key }) => {
            const map: Record<string, string> = {
              dashboard: "/",
              strategies: "/strategies",
              lab: "/lab",
              news: "/news",
              logs: "/logs",
              settings: "/settings",
            };
            nav(map[key]);
          }}
          items={menuItems}
        />
      </Sider>
      <Layout className={selected === "lab" ? "lab-layout" : undefined}>
        <Header
          style={{
            background: "#fff",
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            paddingInline: 16,
            borderBottom: "1px solid #2a3441",
            gap: 12,
          }}
        >
          <div className="top-status" style={{ display: "flex", flexWrap: "wrap", gap: 8, alignItems: "center" }}>
            <Segmented
              value={venue}
              onChange={(v) => setVenue(v as Venue)}
              options={[
                { label: "Gate", value: "gate" },
                { label: "Dlsm", value: "gold" },
              ]}
            />
            <Tag color={venue === "gold" ? "gold" : "geekblue"}>{label}</Tag>
            <Tag color="geekblue">{overview?.execution_mode || "DRY_RUN"}</Tag>
            {venue === "gate" ? (
              <>
                <Tag color={marketSourceColor}>行情: {marketSourceLabel}</Tag>
                {warmups.length > 0 && (
                  <Tag color={backfillFailed ? "error" : "processing"}>
                    预热 {
                      warmups[0][0]
                    }{" "}
                    {Number(warmups[0][1]?.bars ?? 0)}/{Number(warmups[0][1]?.needed ?? 40)}
                    {Number(warmups[0][1]?.eta_min ?? 0) > 0
                      ? ` · 约 ${Math.round(Number(warmups[0][1]?.eta_min) / 60)}h`
                      : ""}
                    {warmups.length > 1 ? ` +${warmups.length - 1}` : ""}
                  </Tag>
                )}
                <Tag color={overview?.channels?.feed_alive ? "success" : "warning"}>
                  Feed:{" "}
                  {overview?.mock_market
                    ? "仿真行情"
                    : `WS ${overview?.channels?.feed_latency_ms?.toFixed?.(0) ?? "-"}ms`}
                </Tag>
                <Tag color={overview?.channels?.orchestrator_alive ? "success" : "warning"}>编排器</Tag>
                <Tag color={channelStatus === "MOCK" || channelStatus === "VERIFIED" ? "success" : "error"}>
                  Gate: {channelStatus}
                </Tag>
                <Tag color={overview?.trading_ready ? "success" : "default"}>
                  Ready: {overview?.boot_stage || ready?.boot_stage || "-"}
                </Tag>
                <Tag color={overview?.reconcile_ok || ready?.reconcile?.ok ? "success" : "warning"}>
                  对账: {overview?.reconcile_ok || ready?.reconcile?.ok ? "OK" : "待修复"}
                </Tag>
                <Tag>
                  私有WS: {overview?.channels?.private_ws_status || ready?.channels?.private_ws_status || "-"}
                </Tag>
                {overview?.liq_level && (
                  <Tag color={autoReduce ? "success" : "warning"}>自动处置: {autoReduce ? "开" : "关"}</Tag>
                )}
                {overview?.liq_level && overview.liq_level !== "NORMAL" && (
                  <Tag
                    color={
                      overview.liq_level === "WATCH" ? "gold" : overview.liq_level === "WARN" ? "orange" : "red"
                    }
                  >
                    距强平 {overview.liq_level}
                    {overview.liq_min_room_pct != null
                      ? ` ${Number(overview.liq_min_room_pct).toFixed(2)}%`
                      : ""}
                  </Tag>
                )}
                {overview?.ai_budget?.circuit_open && <Tag color="orange">AI 熔断</Tag>}
                {rateAssumedLow && (
                  <Tag color="orange">
                    r 假设偏低 {(rateObserved * 100).toFixed(3)}%&gt;{(rateAssumed * 100).toFixed(3)}%
                  </Tag>
                )}
                {overview?.ai_budget?.exhausted && <Tag color="red">AI 预算耗尽，新开仓已暂停</Tag>}
                <Tag color={newsColor}>
                  News: {newsPhase}
                  {newsTrust && newsTrust !== "OK" ? `/${newsTrust}` : ""}
                </Tag>
              </>
            ) : (
              <>
                <Tag>行情: MT5（待接）</Tag>
                <Tag color={channelStatus === "VERIFIED" ? "success" : "warning"}>MT5: {channelStatus}</Tag>
                <Tag color="default">阶段: {overview?.boot_stage || ready?.boot_stage || "STRATEGY_ONLY"}</Tag>
                <Tag>
                  策略运行: {overview?.strategy_counts?.running ?? 0}/{overview?.strategy_counts?.total ?? 0}
                </Tag>
              </>
            )}
          </div>
          <KillSwitchButton active={!!overview?.kill_switch} />
        </Header>
        <Content>
          <SnapshotContext.Provider value={{ overview, ready, refresh }}>
            <Routes>
              <Route path="/" element={<Dashboard />} />
              <Route path="/strategies" element={<StrategyManager />} />
              {venue === "gate" && <Route path="/lab" element={<StrategyLab />} />}
              <Route path="/news" element={<NewsIntelPage />} />
              <Route path="/logs" element={<TradeLogs />} />
              <Route path="/settings" element={<SystemSettings />} />
              <Route path="*" element={<Navigate to="/" replace />} />
            </Routes>
          </SnapshotContext.Provider>
          <Typography.Paragraph style={{ padding: "0 20px 20px", color: "#8b9bb0" }}>
            {venue === "gold"
              ? "黄金通道 v0.1 · 策略导入/本地启停 · MT5 执行后续接入 · 本机单用户"
              : "v1.0.8 · NewsIntel 加固 · 本机单用户 · 默认 Dry-Run"}
          </Typography.Paragraph>
        </Content>
      </Layout>
    </Layout>
  );
}

export default function App() {
  return (
    <BrowserRouter>
      <VenueProvider>
        <Shell />
      </VenueProvider>
    </BrowserRouter>
  );
}
