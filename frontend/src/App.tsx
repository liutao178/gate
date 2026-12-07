import { useEffect, useState } from "react";
import { Layout, Menu, Tag, Typography } from "antd";
import {
  DashboardOutlined,
  SettingOutlined,
  StockOutlined,
  FileSearchOutlined,
  AlertOutlined,
} from "@ant-design/icons";
import { BrowserRouter, Navigate, Route, Routes, useLocation, useNavigate } from "react-router-dom";
import Dashboard from "./pages/Dashboard";
import StrategyManager from "./pages/StrategyManager";
import TradeLogs from "./pages/TradeLogs";
import SystemSettings from "./pages/SystemSettings";
import NewsIntelPage from "./pages/NewsIntel";
import KillSwitchButton from "./components/KillSwitchButton";
import { getOverview, getReady } from "./api/client";

const { Header, Sider, Content } = Layout;

function Shell() {
  const nav = useNavigate();
  const loc = useLocation();
  const [collapsed, setCollapsed] = useState(false);
  const [overview, setOverview] = useState<any>(null);
  const [ready, setReady] = useState<any>(null);

  useEffect(() => {
    const tick = async () => {
      try {
        setOverview(await getOverview());
        setReady(await getReady());
      } catch {
        /* backend may be starting */
      }
    };
    tick();
    const t = setInterval(tick, 5000);
    return () => clearInterval(t);
  }, []);

  const selected = loc.pathname.startsWith("/strategies")
    ? "strategies"
    : loc.pathname.startsWith("/logs")
      ? "logs"
      : loc.pathname.startsWith("/settings")
        ? "settings"
        : loc.pathname.startsWith("/news")
          ? "news"
          : "dashboard";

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

  return (
    <Layout style={{ minHeight: "100vh", background: "transparent" }}>
      <Sider collapsible collapsed={collapsed} onCollapse={setCollapsed} theme="dark">
        <div style={{ padding: 16, fontWeight: 700 }}>Gate AI</div>
        <Menu
          theme="dark"
          mode="inline"
          selectedKeys={[selected]}
          onClick={({ key }) => {
            const map: Record<string, string> = {
              dashboard: "/",
              strategies: "/strategies",
              news: "/news",
              logs: "/logs",
              settings: "/settings",
            };
            nav(map[key]);
          }}
          items={[
            { key: "dashboard", icon: <DashboardOutlined />, label: "交易总览" },
            { key: "strategies", icon: <StockOutlined />, label: "策略管理" },
            { key: "news", icon: <AlertOutlined />, label: "消息情报" },
            { key: "logs", icon: <FileSearchOutlined />, label: "流水审计" },
            { key: "settings", icon: <SettingOutlined />, label: "系统设置" },
          ]}
        />
      </Sider>
      <Layout>
        <Header
          style={{
            background: "#121821",
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            paddingInline: 16,
            borderBottom: "1px solid #2a3441",
          }}
        >
          <div className="top-status">
            <Tag color="geekblue">{overview?.execution_mode || "DRY_RUN"}</Tag>
            <Tag>{overview?.mock_market ? "行情: Mock" : "行情: Gate WS"}</Tag>
            <Tag color={overview?.channels?.feed_alive ? "success" : "warning"}>
              Feed: {overview?.mock_market ? "仿真行情" : `WS ${overview?.channels?.feed_latency_ms?.toFixed?.(0) ?? "-"}ms`}
            </Tag>
            <Tag color={overview?.channels?.orchestrator_alive ? "success" : "warning"}>编排器</Tag>
            <Tag color={overview?.gate_status === "MOCK" || overview?.gate_status === "VERIFIED" ? "success" : "error"}>
              Gate: {overview?.gate_status || ready?.gate?.status || "UNVERIFIED"}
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
            {overview?.liq_level && overview.liq_level !== "NORMAL" && (
              <Tag color={overview.liq_level === "WATCH" ? "gold" : overview.liq_level === "WARN" ? "orange" : "red"}>
                距强平 {overview.liq_level}
                {overview.liq_min_room_pct != null ? ` ${Number(overview.liq_min_room_pct).toFixed(2)}%` : ""}
              </Tag>
            )}
            {overview?.ai_budget?.circuit_open && <Tag color="orange">AI 熔断</Tag>}
            {overview?.ai_budget?.exhausted && <Tag color="red">AI 预算耗尽，新开仓已暂停</Tag>}
            <Tag color={newsColor}>
              News: {newsPhase}
              {newsTrust && newsTrust !== "OK" ? `/${newsTrust}` : ""}
            </Tag>
          </div>
          <KillSwitchButton active={!!overview?.kill_switch} />
        </Header>
        <Content>
          <Routes>
            <Route path="/" element={<Dashboard />} />
            <Route path="/strategies" element={<StrategyManager />} />
            <Route path="/news" element={<NewsIntelPage />} />
            <Route path="/logs" element={<TradeLogs />} />
            <Route path="/settings" element={<SystemSettings />} />
            <Route path="*" element={<Navigate to="/" replace />} />
          </Routes>
          <Typography.Paragraph style={{ padding: "0 20px 20px", color: "#8b9bb0" }}>
            v1.0.8 · NewsIntel 加固 · 本机单用户 · 默认 Dry-Run
          </Typography.Paragraph>
        </Content>
      </Layout>
    </Layout>
  );
}

export default function App() {
  return (
    <BrowserRouter>
      <Shell />
    </BrowserRouter>
  );
}
