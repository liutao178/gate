import { useEffect, useRef, useState } from "react";
import { Card, Col, Progress, Row, Select, Space, Table, Tag, Typography, Button, message, Alert } from "antd";
import { createChart, type CandlestickData, type IChartApi, type UTCTimestamp } from "lightweight-charts";
import { closePosition, getKlines } from "../api/client";
import EventStream from "../components/EventStream";
import { MARGIN_MODE_LABEL, POSITION_MODE_LABEL, SIGNAL_LABEL, label } from "../utils/labels";
import { useSnapshot } from "../state/SnapshotContext";
import { useVenue } from "../venue/useVenue";

/** Backend candle rows → lightweight-charts format. */
function toCandles(data: any) {
  const bars = new Map<UTCTimestamp, CandlestickData<UTCTimestamp>>();
  for (const { ts, open, high, low, close } of data?.candles || []) {
    if (!Number.isFinite(ts)) continue;
    bars.set(ts, { time: ts, open, high, low, close });
  }
  return Array.from(bars.values()).sort((left, right) => left.time - right.time);
}

/**
 * Fills → chart markers.
 *
 * lightweight-charts only draws a marker when its `time` matches a data point exactly, and
 * the backend returns real execution timestamps. So each fill is snapped down to the bar it
 * belongs to, drops out if that bar isn't loaded, and the list is sorted ascending (the API
 * returns newest first, which the library rejects).
 */
function toMarkers(data: any, tfSeconds: number) {
  const bars = new Set<number>((data?.candles || []).map((c: any) => c.ts as number));
  const used = new Set<string>();

  return (data?.markers || [])
    .map((m: any) => {
      const price = Number(m.price);
      const time = Math.floor(Number(m.time) / tfSeconds) * tfSeconds;
      // `price <= 0` shows up for NEWS_INTEL / cancel-only rows — nothing to plot.
      if (!Number.isFinite(price) || price <= 0 || !bars.has(time)) return null;
      const isBuy = String(m.side).toUpperCase() === "BUY";
      return {
        time: time as any,
        position: (isBuy ? "belowBar" : "aboveBar") as "belowBar" | "aboveBar",
        color: isBuy ? "#26a69a" : "#ef5350",
        shape: (isBuy ? "arrowUp" : "arrowDown") as "arrowUp" | "arrowDown",
        text: `${isBuy ? "买" : "卖"} ${price.toFixed(2)}`,
        _key: `${time}:${m.side}:${price.toFixed(2)}`,
      };
    })
    .filter((m: any): m is NonNullable<typeof m> => m !== null)
    .filter((m: any) => {
      if (used.has(m._key)) return false;      // same fill returned twice
      used.add(m._key);
      return true;
    })
    .sort((a: any, b: any) => a.time - b.time);
}

const TF_SECONDS: Record<string, number> = {
  "1m": 60,
  "5m": 300,
  "15m": 900,
  "30m": 1800,
  "1h": 3600,
  "4h": 14400,
  "1d": 86400,
};

export default function Dashboard() {
  const { venue } = useVenue();
  const isGold = venue === "gold";
  // Shared live snapshot from the App shell — this page no longer polls on its own.
  const { overview, refresh } = useSnapshot();
  const [symbol, setSymbol] = useState(isGold ? "XAUUSD" : "BTC_USDT");
  const chartRef = useRef<HTMLDivElement>(null);
  const chartApi = useRef<IChartApi | null>(null);
  const seriesRef = useRef<any>(null);

  useEffect(() => {
    setSymbol(venue === "gold" ? "XAUUSD" : "BTC_USDT");
  }, [venue]);

  useEffect(() => {
    if (!chartRef.current) return;
    if (!chartApi.current) {
      chartApi.current = createChart(chartRef.current, {
        height: 360,
        layout: { background: { color: "#171d25" }, textColor: "#c9d4e3" },
        grid: { vertLines: { color: "#2a3441" }, horzLines: { color: "#2a3441" } },
      });
      seriesRef.current = chartApi.current.addCandlestickSeries();
    }
    // Full (re)load only when the symbol changes — adapt the viewport then, and only then.
    let cancelled = false;
    getKlines(symbol, "15m", true)
      .then((data) => {
        if (cancelled) return;
        seriesRef.current?.setData(toCandles(data));
        seriesRef.current?.setMarkers(toMarkers(data, TF_SECONDS["15m"]));
        chartApi.current?.timeScale().fitContent();
      })
      .catch(console.error);
    return () => {
      cancelled = true;
    };
  }, [symbol]);

  useEffect(() => {
    // Refresh the candles without touching the viewport, so panning/zooming survives.
    // 15m candles do not need a 5 s refresh; this used to re-fetch 500 candles on every
    // price tick and reset the chart because of the `fitContent()` above.
    const t = setInterval(() => {
      if (document.hidden) return;
      getKlines(symbol, "15m", true)
        .then((data) => {
          seriesRef.current?.setData(toCandles(data));
          seriesRef.current?.setMarkers(toMarkers(data, TF_SECONDS["15m"]));
        })
        .catch(console.error);
    }, 30000);
    return () => clearInterval(t);
  }, [symbol]);

  const events = overview?.channels?.recent_events || [];
  // Audit rows ship with the snapshot so the feed can show what became of each signal.
  const decisions = overview?.recent_decisions || [];

  return (
    <div className="page-wrap">
      {isGold && (
        <Alert
          type="info"
          showIcon
          style={{ marginBottom: 12 }}
          title={overview?.note || "黄金通道：策略管理已可用，MT5 行情与下单待接入"}
        />
      )}
      <div className="metric-grid">
        <Card size="small" title="账户权益 / 今日盈亏">
          <Typography.Title level={4} style={{ margin: 0 }}>
            {overview?.account_equity_usdt ?? overview?.equity ?? "-"}{" "}
            {isGold ? "" : "USDT"}
          </Typography.Title>
          <div>今日盈亏：{overview?.today_pnl ?? "0"}</div>
        </Card>
        <Card size="small" title="策略">
          运行中{" "}
          {overview?.running_strategies ?? overview?.strategy_counts?.running ?? 0} /{" "}
          {overview?.total_strategies ?? overview?.strategy_counts?.total ?? 0}
        </Card>
        <Card size="small" title="今日触发 / 拦截">
          {overview?.today_triggers ?? 0} / {overview?.today_intercepts ?? 0}
        </Card>
        <Card size="small" title="风险敞口">
          <Progress percent={Math.min(100, Math.round((overview?.exposure_pct || 0) * 100))} />
          <div>{overview?.exposure_usdt ?? "0"} USDT</div>
        </Card>
      </div>

      <Row gutter={16}>
        <Col span={16}>
          <Card
            title={
              <Space>
                K 线
                <Select
                  value={symbol}
                  style={{ width: 140 }}
                  onChange={setSymbol}
                  options={(isGold ? ["XAUUSD", "XAGUSD", "EURUSD"] : ["BTC_USDT", "ETH_USDT", "SOL_USDT"]).map(
                    (s) => ({ value: s, label: s }),
                  )}
                />
              </Space>
            }
          >
            <div ref={chartRef} />
          </Card>
        </Col>
        <Col span={8}>
          <EventStream events={events} decisions={decisions} isGold={isGold} />
        </Col>
      </Row>

      <Card title="活跃持仓" style={{ marginTop: 16 }}>
        <Table
          rowKey="id"
          size="small"
          dataSource={overview?.positions || []}
          pagination={false}
          columns={[
            { title: "币种", dataIndex: "symbol" },
            {
              title: "方向",
              dataIndex: "side",
              render: (v: string) => (
                <span
                  style={{ color: v === "LONG" ? "#26a69a" : v === "SHORT" ? "#ef5350" : undefined }}
                  title={v}
                >
                  {label(SIGNAL_LABEL, v)}
                </span>
              ),
            },
            { title: "数量", dataIndex: "quantity" },
            { title: "开仓价", dataIndex: "entry_price" },
            { title: "标记价", dataIndex: "mark_price" },
            { title: "止损", dataIndex: "stop_loss_price" },
            { title: "止盈", dataIndex: "take_profit_price" },
            { title: "持仓模式", dataIndex: "position_mode", render: (v: string) => <span title={v}>{label(POSITION_MODE_LABEL, v)}</span> },
            { title: "保证金", dataIndex: "pos_margin_mode", render: (v: string) => <span title={v}>{label(MARGIN_MODE_LABEL, v)}</span> },
            { title: "止损版本", dataIndex: "stop_version" },
            { title: "杠杆", dataIndex: "leverage" },
            { title: "浮动盈亏", dataIndex: "unrealized_pnl" },
            {
              title: "强平价 / 距离",
              render: (_: unknown, row: any) => {
                const l = row.liq;
                if (!l) return "-";
                if (l.status === "UNKNOWN") return <Tag color="orange">强平价缺失</Tag>;
                if (l.status === "FAR") return <Tag color="green">远离强平</Tag>;
                const color = { NORMAL: "green", WATCH: "gold", WARN: "orange", CRITICAL: "red", FLATTEN: "red" }[
                  l.level as string
                ];
                return (
                  <span>
                    {Number(l.liq_price).toFixed(2)} <Tag color={color}>{l.room_pct.toFixed(2)}%</Tag>
                  </span>
                );
              },
            },
            {
              title: "操作",
              render: (_: unknown, row: any) => (
                <Button
                  danger
                  size="small"
                  onClick={async () => {
                    await closePosition(row.id);
                    message.success("已提交平仓");
                    refresh();
                  }}
                >
                  手动市价平仓
                </Button>
              ),
            },
          ]}
        />
      </Card>
    </div>
  );
}
