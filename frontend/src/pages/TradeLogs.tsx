import { useEffect, useState } from "react";
import { Button, Modal, Table, Tabs, Tag, Typography } from "antd";
import { getAlerts, getAuditLogs, getOrders, getPositions, getReconcileRuns } from "../api/client";
import { formatDateTime } from "../utils/datetime";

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
                  { title: "方向", dataIndex: "side" },
                  { title: "通道", dataIndex: "exec_channel" },
                  { title: "状态", dataIndex: "status" },
                  { title: "数量", dataIndex: "quantity" },
                  { title: "均价", dataIndex: "average_fill_price" },
                  { title: "TIF", dataIndex: "time_in_force" },
                  { title: "模式", dataIndex: "execution_mode" },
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
                  { title: "方向", dataIndex: "side" },
                  {
                    title: "状态",
                    dataIndex: "status",
                    render: (v: string) => (
                      <Tag color={v === "OPEN" ? "green" : v === "CLOSED" ? "default" : "orange"}>
                        {v}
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
                      const color = v === "UNKNOWN_LEGACY" ? undefined : v.includes("STOP") || v.includes("LIQ") || v.includes("ADL") ? "red" : "blue";
                      return <Tag color={color}>{v}</Tag>;
                    },
                  },
                  { title: "模式", dataIndex: "execution_mode" },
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
                    render: (v) => <Tag>{v}</Tag>,
                  },
                  { title: "信号", dataIndex: "signal_direction" },
                  { title: "AI来源", dataIndex: "ai_source" },
                  { title: "供应商", dataIndex: "ai_provider" },
                  { title: "模型", dataIndex: "ai_model" },
                  { title: "风控", dataIndex: "risk_reason" },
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
                  { title: "触发", dataIndex: "trigger" },
                  { title: "币种", dataIndex: "symbol" },
                  {
                    title: "通过",
                    dataIndex: "ok",
                    render: (v) => <Tag color={v ? "success" : "error"}>{v ? "OK" : "FAIL"}</Tag>,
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
                  { title: "级别", dataIndex: "level", render: (v) => <Tag color={v === "P0" ? "red" : "orange"}>{v}</Tag> },
                  { title: "事件", dataIndex: "event_key" },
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
