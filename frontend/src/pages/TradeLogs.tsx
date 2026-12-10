import { useEffect, useState } from "react";
import { Button, Modal, Table, Tabs, Tag, Typography } from "antd";
import { getAlerts, getAuditLogs, getOrders, getPositions, getReconcileRuns } from "../api/client";
import { formatDateTime } from "../utils/datetime";
import {
  ALERT_EVENT_LABEL,
  ALERT_LEVEL_LABEL,
  CLOSE_REASON_LABEL,
  EXECUTION_MODE_LABEL,
  EXEC_CHANNEL_LABEL,
  FINAL_ACTION_LABEL,
  FINAL_ACTION_TONE,
  ORDER_SIDE_LABEL,
  ORDER_STATUS_LABEL,
  ORDER_STATUS_TONE,
  POSITION_STATUS_LABEL,
  RECONCILE_TRIGGER_LABEL,
  RISK_REASON_LABEL,
  TIF_LABEL,
  TONE_COLOR,
  label,
} from "../utils/labels";

/**
 * Prices come back as strings carrying float artefacts (`89618.161200000002`) or a fixed
 * 12-decimal tail (`100000.000000000000`). Trim to the shortest faithful form.
 */
function fmtPrice(v: string | null | undefined): string {
  if (v == null || v === "") return "—";
  const n = Number(v);
  if (!Number.isFinite(n)) return String(v);
  return n.toFixed(8).replace(/\.?0+$/, "") || "0";
}

/**
 * 中文名 + 原代码悬浮提示。
 *
 * 表格里只显示中文（“风控拦截”而不是 `RISK_REJECTED`），但鼠标悬停仍能看到原始代码——
 * 排查问题时不用回头查库，也不用把中文串拿去 grep。
 */
function Zh({ code, map }: { code: unknown; map: Record<string, string> }) {
  const text = label(map, code);
  return <span title={code == null ? undefined : String(code)}>{text}</span>;
}

/** 方向类文字：做多/买入绿，做空/卖出红。 */
function SideText({ code }: { code: unknown }) {
  const text = label(ORDER_SIDE_LABEL, code);
  const color = text === "买入" || text === "做多" ? "#26a69a" : text === "卖出" || text === "做空" ? "#ef5350" : undefined;
  return (
    <span style={{ color }} title={code == null ? undefined : String(code)}>
      {text}
    </span>
  );
}

export default function TradeLogs() {
  const [orders, setOrders] = useState<any[]>([]);
  const [positions, setPositions] = useState<any[]>([]);
  const [audits, setAudits] = useState<any[]>([]);
  const [reconciles, setReconciles] = useState<any[]>([]);
  const [alerts, setAlerts] = useState<any[]>([]);
  const [snap, setSnap] = useState<any>(null);

  const reload = async () => {
    const [o, p, a, r, al] = await Promise.all([
      getOrders({ page: 1, page_size: 50 }),
      getPositions({ page: 1, page_size: 50 }),
      getAuditLogs({ page: 1, page_size: 50 }),
      getReconcileRuns({ page: 1, page_size: 50 }),
      getAlerts({ page: 1, page_size: 50 }),
    ]);
    setOrders(o.items || []);
    setPositions(p.items || []);
    setAudits(a.items || []);
    setReconciles(r.items || []);
    setAlerts(al.items || []);
  };

  useEffect(() => {
    reload().catch(console.error);
  }, []);

  return (
    <div className="page-wrap">
      <Tabs
        items={[
          {
            key: "orders",
            label: "委托与成交流水",
            children: (
              <Table
                rowKey="id"
                dataSource={orders}
                columns={[
                  { title: "ID", dataIndex: "id", width: 70 },
                  { title: "币种", dataIndex: "symbol" },
                  { title: "方向", dataIndex: "side", render: (v: string) => <SideText code={v} /> },
                  { title: "通道", dataIndex: "exec_channel", render: (v: string) => <Zh code={v} map={EXEC_CHANNEL_LABEL} /> },
                  {
                    title: "状态",
                    dataIndex: "status",
                    render: (v: string) => (
                      <Tag color={TONE_COLOR[ORDER_STATUS_TONE[v] ?? "muted"]} title={v}>
                        {label(ORDER_STATUS_LABEL, v)}
                      </Tag>
                    ),
                  },
                  { title: "数量", dataIndex: "quantity" },
                  { title: "均价", dataIndex: "average_fill_price" },
                  { title: "有效方式", dataIndex: "time_in_force", render: (v: string) => <Zh code={v} map={TIF_LABEL} /> },
                  { title: "执行模式", dataIndex: "execution_mode", render: (v: string) => <Zh code={v} map={EXECUTION_MODE_LABEL} /> },
                  { title: "限流重试", dataIndex: "rate_limit_retry_count" },
                  { title: "时间", dataIndex: "created_at", render: formatDateTime },
                ]}
              />
            ),
          },
          {
            key: "positions",
            label: "仓位记录",
            children: (
              <Table
                rowKey="id"
                dataSource={positions}
                size="small"
                columns={[
                  { title: "ID", dataIndex: "id", width: 60 },
                  { title: "币种", dataIndex: "symbol" },
                  { title: "方向", dataIndex: "side", render: (v: string) => <SideText code={v} /> },
                  {
                    title: "状态",
                    dataIndex: "status",
                    render: (v: string) => (
                      <Tag color={v === "OPEN" ? "green" : v === "CLOSED" ? "default" : "orange"} title={v}>
                        {label(POSITION_STATUS_LABEL, v)}
                      </Tag>
                    ),
                  },
                  { title: "数量", dataIndex: "quantity", render: (v: string) => fmtPrice(v) },
                  { title: "开仓价", dataIndex: "entry_price", render: (v: string) => fmtPrice(v) },
                  {
                    title: "平仓价",
                    dataIndex: "exit_price",
                    // Legacy rows were closed without a price ever being recorded.
                    render: (v: string | null) =>
                      v == null ? <Typography.Text type="secondary">—</Typography.Text> : fmtPrice(v),
                  },
                  {
                    title: "已实现盈亏",
                    dataIndex: "realized_pnl",
                    render: (v: string) => (
                      <span style={{ color: Number(v) < 0 ? "#ff7875" : Number(v) > 0 ? "#73d13d" : undefined }}>
                        {Number(v).toFixed(4)}
                      </span>
                    ),
                  },
                  {
                    title: "平仓原因",
                    dataIndex: "close_reason",
                    render: (v: string | null) => {
                      if (!v) return <Typography.Text type="secondary">—</Typography.Text>;
                      // UNKNOWN_LEGACY: closed before close reasons were recorded; not an error.
                      const color =
                        v === "UNKNOWN_LEGACY"
                          ? undefined
                          : v.includes("STOP") || v.includes("LIQ") || v.includes("ADL")
                            ? "red"
                            : "blue";
                      return (
                        <Tag color={color} title={v}>
                          {label(CLOSE_REASON_LABEL, v)}
                        </Tag>
                      );
                    },
                  },
                  { title: "执行模式", dataIndex: "execution_mode", render: (v: string) => <Zh code={v} map={EXECUTION_MODE_LABEL} /> },
                  { title: "开仓时间", dataIndex: "opened_at", render: formatDateTime },
                  { title: "平仓时间", dataIndex: "closed_at", render: formatDateTime },
                ]}
              />
            ),
          },
          {
            key: "audit",
            label: "AI 研判与风控审计",
            children: (
              <Table
                rowKey="id"
                dataSource={audits}
                columns={[
                  { title: "时间", dataIndex: "created_at", render: formatDateTime },
                  { title: "币种", dataIndex: "symbol" },
                  {
                    title: "最终动作",
                    dataIndex: "final_action",
                    render: (v: string) => (
                      <Tag color={TONE_COLOR[FINAL_ACTION_TONE[v] ?? "muted"]} title={v}>
                        {label(FINAL_ACTION_LABEL, v)}
                      </Tag>
                    ),
                  },
                  { title: "信号", dataIndex: "signal_direction", render: (v: string) => <SideText code={v} /> },
                  { title: "AI来源", dataIndex: "ai_source" },
                  { title: "供应商", dataIndex: "ai_provider" },
                  { title: "模型", dataIndex: "ai_model" },
                  { title: "风控", dataIndex: "risk_reason", render: (v: string | null) => (v ? <Zh code={v} map={RISK_REASON_LABEL} /> : "-") },
                  {
                    title: "详情",
                    render: (_, row) => (
                      <Button size="small" onClick={() => setSnap(row)}>
                        查看决策快照
                      </Button>
                    ),
                  },
                ]}
              />
            ),
          },
          {
            key: "reconcile",
            label: "对账记录",
            children: (
              <Table
                rowKey="id"
                dataSource={reconciles}
                columns={[
                  { title: "ID", dataIndex: "id", width: 70 },
                  { title: "触发", dataIndex: "trigger", render: (v: string) => <Zh code={v} map={RECONCILE_TRIGGER_LABEL} /> },
                  { title: "币种", dataIndex: "symbol" },
                  {
                    title: "通过",
                    dataIndex: "ok",
                    render: (v) => <Tag color={v ? "success" : "error"}>{v ? "通过" : "失败"}</Tag>,
                  },
                  { title: "漂移数", dataIndex: "drift_count" },
                  { title: "摘要", dataIndex: "summary" },
                  { title: "时间", dataIndex: "created_at", render: formatDateTime },
                ]}
              />
            ),
          },
          {
            key: "alerts",
            label: "告警",
            children: (
              <Table
                rowKey="id"
                dataSource={alerts}
                columns={[
                  { title: "级别", dataIndex: "level", render: (v) => <Tag color={v === "P0" ? "red" : "orange"} title={v}>{label(ALERT_LEVEL_LABEL, v)}</Tag> },
                  { title: "事件", dataIndex: "event_key", render: (v: string) => <Zh code={v} map={ALERT_EVENT_LABEL} /> },
                  { title: "标题", dataIndex: "title" },
                  { title: "内容", dataIndex: "message", render: (v) => <Typography.Text style={{maxWidth: 300}} ellipsis={{tooltip: true}}>{v}</Typography.Text> },
                  { title: "已投递", dataIndex: "delivered", render: (v) => (v ? "是" : "否") },
                  { title: "时间", dataIndex: "created_at", render: formatDateTime },
                ]}
                // scroll={{x: 'max-content'}}
              />
            ),
          },
        ]}
      />
      <Modal open={!!snap} onCancel={() => setSnap(null)} onOk={() => setSnap(null)} width={720} title="决策快照">
        {snap && (
          <pre style={{ whiteSpace: "pre-wrap", maxHeight: 480, overflow: "auto" }}>
            {JSON.stringify(
              {
                indicators: snap.indicators_snapshot,
                ai_reasoning: snap.ai_reasoning,
                ai_confidence: snap.ai_confidence,
                ai_source: snap.ai_source,
                ai_provider: snap.ai_provider,
                ai_model: snap.ai_model,
                risk_reason: snap.risk_reason,
                final_action: snap.final_action,
              },
              null,
              2
            )}
          </pre>
        )}
      </Modal>
    </div>
  );
}
