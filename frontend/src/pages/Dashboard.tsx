import { useEffect, useRef, useState } from "react";
import { Card, Col, Progress, Row, Select, Space, Table, Tag, Timeline, Typography, Button, message } from "antd";
import { createChart, type IChartApi } from "lightweight-charts";
import { closePosition, getKlines, getOverview } from "../api/client";

export default function Dashboard() {
  const [overview, setOverview] = useState<any>(null);
  const [symbol, setSymbol] = useState("BTC_USDT");
  const chartRef = useRef<HTMLDivElement>(null);
  const chartApi = useRef<IChartApi | null>(null);
  const seriesRef = useRef<any>(null);

  const load = async () => {
    const ov = await getOverview();
    setOverview(ov);
  };

  useEffect(() => {
    load().catch(console.error);
    const t = setInterval(() => load().catch(console.error), (overview?.poll_interval_seconds || 5) * 1000);
    return () => clearInterval(t);
  }, [overview?.poll_interval_seconds]);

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
    getKlines(symbol, "15m").then((data) => {
      const candles = (data.candles || []).map((c: any) => ({
        time: c.ts as number,
        open: c.open,
        high: c.high,
        low: c.low,
        close: c.close,
      }));
      seriesRef.current?.setData(candles);
      chartApi.current?.timeScale().fitContent();
    });
  }, [symbol, overview?.channels?.latest_prices?.[symbol]]);

  const events = overview?.channels?.recent_events || [];

  return (
    <div className="page-wrap">
      <div className="metric-grid">
        <Card size="small" title="账户权益 / 今日盈亏">
          <Typography.Title level={4} style={{ margin: 0 }}>
            {overview?.account_equity_usdt ?? "-"} USDT
          </Typography.Title>
          <div>今日盈亏：{overview?.today_pnl ?? "0"}</div>
        </Card>
        <Card size="small" title="策略">
          运行中 {overview?.running_strategies ?? 0} / {overview?.total_strategies ?? 0}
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
                  options={["BTC_USDT", "ETH_USDT", "SOL_USDT"].map((s) => ({ value: s, label: s }))}
                />
              </Space>
            }
          >
            <div ref={chartRef} />
          </Card>
        </Col>
        <Col span={8}>
          <Card title="事件流" styles={{ body: { maxHeight: 400, overflow: "auto" } }}>
            <Timeline
              items={events.map((e: any) => ({
                color:
                  e.event_type === "STOP"
                    ? "red"
                    : e.source === "STRATEGY_SIGNAL"
                      ? "blue"
                      : "gray",
                children: (
                  <div>
                    <Tag>{e.event_type}</Tag>
                    <Tag color="processing">{e.source}</Tag>
                    <div>
                      {e.symbol} · strategy={e.strategy_id ?? "-"}
                    </div>
                  </div>
                ),
              }))}
            />
          </Card>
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
            { title: "方向", dataIndex: "side" },
            { title: "数量", dataIndex: "quantity" },
            { title: "开仓价", dataIndex: "entry_price" },
            { title: "标记价", dataIndex: "mark_price" },
            { title: "止损", dataIndex: "stop_loss_price" },
            { title: "止盈", dataIndex: "take_profit_price" },
            { title: "持仓模式", dataIndex: "position_mode" },
            { title: "保证金", dataIndex: "pos_margin_mode" },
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
                    load();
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
