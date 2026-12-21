import { useCallback, useEffect, useRef, useState } from "react";
import { Alert, Badge, Button, Card, Col, Row, Segmented, Space, Spin, Table, Tabs, Tag, Typography } from "antd";
import { ReloadOutlined } from "@ant-design/icons";
import { createChart, type UTCTimestamp } from "lightweight-charts";
import { useSnapshot } from "../state/SnapshotContext";

const names = ["original", "filtered", "relaxed", "trailing"] as const;
type Name = (typeof names)[number];
type Groups<T> = Record<Name, T>;
type Position = { side: string; opened: number; entry: number; qty: number; stop: number; target: number; fee: number; trailing_active?: boolean };
type Trade = Position & { closed: number; exit_price: number; net: number; reason: string; exit_fee?: number; slippage?: number };
type Account = { cash: number; position: Position | null; trades: Trade[]; max_drawdown: number };
type Point = Partial<Groups<number>> & { ts: number };
type Decision = { name: Name; ts: number; direction: string; reason: string };
type Lab = {
  start: number; starts?: Groups<number>; cursor: number; observed_minutes: number; price?: number; accounts: Groups<Account>;
  equity: Groups<number>; signals: Groups<number>; history?: Point[]; decisions?: Decision[];
  params: Groups<{ ema_fast: number; ema_slow: number }>;
  filters: { regime: number; hourly: number; four_hour: number };
};
const colors = { original: "#2664db", filtered: "#008679", relaxed: "#b76008", trailing: "#7945bc" };
const labels = { original: "A 原版", filtered: "B 严格过滤", relaxed: "C 宽松过滤", trailing: "D 移动止盈" };
const exits: Record<string, string> = { TP: "止盈", SL: "止损", TRAIL: "移动保护退出" };
const reasons: Record<string, string> = {
  votes: "三个周期中同向不足两个",
  not_sampled: "本分钟未采样", no_signal: "未满足 EMA 回调条件", regime: "15 分钟环境不支持该方向",
  hourly: "1 小时趋势不一致", four_hour: "4 小时趋势不一致", pending: "等待下一分钟撮合",
  occupied: "已有持仓", cooldown: "冷却期内", drawdown: "达到回撤上限", stop_distance: "止损距离不合规",
  size: "未达到最小下单量", unfilled: "限价未成交", filled: "虚拟成交",
};
const money = (value: number) => value.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const signed = (value: number) => `${value > 0 ? "+" : ""}${money(value)}`;
const clock = (ts: number) => new Date(ts * 1000).toLocaleString("zh-CN", { timeZone: "Asia/Shanghai", hour12: false });
const direction = (value: string) => value === "LONG" ? "做多" : value === "SHORT" ? "做空" : "—";
const trend = (value: number) => value === 1 ? "向上" : value === -1 ? "向下" : "中性";
const label = (name: Name) => <Badge color={colors[name]} text={labels[name]} />;

function Curve({ points }: { points: Point[] }) {
  const element = useRef<HTMLDivElement>(null);
  const [hours, setHours] = useState(24);
  const first = points.slice(-hours * 60 - 1).find((point) => names.every((name) => point[name] != null));
  const last = points.at(-1);
  useEffect(() => {
    if (!element.current || points.length < 2) return;
    const chart = createChart(element.current, {
      autoSize: true, layout: { textColor: "#52657a" }, grid: { vertLines: { visible: false }, horzLines: { color: "#edf1f6" } },
      timeScale: { timeVisible: true, secondsVisible: false, borderVisible: false, minBarSpacing: 0.1 },
      rightPriceScale: { borderVisible: false }, localization: { locale: "zh-CN" },
    });
    for (const name of names) {
      const series = chart.addLineSeries({ color: colors[name], lineWidth: 2, priceLineVisible: false,
        lastValueVisible: false, lineStyle: name === "trailing" || name === "relaxed" ? 2 : 0 });
      series.setData(points.slice(-hours * 60 - 1).flatMap((point) => {
        const value = point[name];
        return value == null ? [] : [{ time: (point.ts + 8 * 3600) as UTCTimestamp, value }];
      }));
    }
    chart.timeScale().fitContent();
    return () => chart.remove();
  }, [points, hours]);
  return <Card title="虚拟权益 · USDT" extra={<Segmented value={hours} onChange={setHours}
    options={[1, 6, 24].map((value) => ({ value, label: `${value}h` }))} />}>
    <Space wrap>{names.map((name) => {
      const value = last?.[name];
      const initial = first?.[name];
      return <span key={name}>{label(name)} {value != null ? money(value) : "—"}
        {value != null && initial != null && ` (${signed(value - initial)})`}</span>;
    })}
      <Typography.Text type="secondary">{first ? `括号内为自 ${clock(first.ts)} 起的同期权益变化（北京时间，含既有持仓）` : "等待四组共同采样"}</Typography.Text>
    </Space>
    {points.length < 2 ? <Typography.Paragraph>等待两个分钟快照后绘制曲线</Typography.Paragraph>
      : <div ref={element} style={{ height: 254, marginTop: 12 }} />}
  </Card>;
}

function Summary({ data, name }: { data: Lab; name: Name }) {
  const { trades, position, max_drawdown } = data.accounts[name];
  const net = data.equity[name] - 2000;
  const wins = trades.filter((item) => item.net > 0);
  const gains = wins.reduce((sum, item) => sum + item.net, 0);
  const loss = trades.reduce((sum, item) => sum + Math.max(-item.net, 0), 0);
  const fees = trades.reduce((sum, item) => sum + item.fee + (item.exit_fee ?? 0), position?.fee ?? 0);
  const slip = trades.reduce((sum, item) => sum + (item.slippage ?? 0), 0);
  const params = data.params[name];
  const metrics = [
    ["信号 / 平仓", `${data.signals[name]} / ${trades.length}`],
    ["胜率", trades.length ? `${(100 * wins.length / trades.length).toFixed(1)}%` : "—"],
    ["利润因子", loss ? (gains / loss).toFixed(2) : gains ? "∞" : "—"],
    ["最大回撤", `${(max_drawdown * 100).toFixed(3)}%`],
    ["手续费", trades.some((item) => item.exit_fee == null) ? "—" : fees.toFixed(4)],
    ["滑点成本", trades.some((item) => item.slippage == null) ? "—" : slip.toFixed(4)],
  ];
  return <Card size="small" style={{ borderTop: `3px solid ${colors[name]}` }}
    title={<Space>{label(name)} EMA {params.ema_fast}/{params.ema_slow}</Space>}
    extra={<Tag>{position ? `${direction(position.side)} · ${position.qty} 张` : "空仓"}</Tag>}>
    <Space wrap align="baseline">
      <Typography.Text strong style={{ fontSize: 26 }}>{money(data.equity[name])}</Typography.Text>
      <Typography.Text type={net < 0 ? "danger" : net > 0 ? "success" : "secondary"}>
        {signed(net)} USDT · {(net / 20).toFixed(3)}%
      </Typography.Text>
    </Space>
    <div>起算 {clock(data.starts?.[name] ?? data.start)} {position?.trailing_active && <Tag color="purple">移动保护已启动</Tag>}</div>
    <Row gutter={[8, 12]} style={{ marginTop: 12 }}>{metrics.map(([key, value]) => <Col key={key} span={8}>
      <Typography.Text type="secondary">{key}</Typography.Text><div>{value}</div>
    </Col>)}</Row>
  </Card>;
}

function Records({ data }: { data: Lab }) {
  const positions = names.flatMap((name) => {
    const account = data.accounts[name];
    return account?.position ? [{ ...account.position, name, unrealized: data.equity[name] - account.cash }] : [];
  });
  const trades = names.flatMap((name) => (data.accounts[name]?.trades ?? []).map((trade) => ({ name, ...trade })))
    .sort((left, right) => right.closed - left.closed);
  const common = [{ title: "策略", dataIndex: "name", render: label },
    { title: "方向", dataIndex: "side", render: direction }, { title: "张数", dataIndex: "qty" },
    { title: "开仓时间", dataIndex: "opened", render: clock }, { title: "开仓价", dataIndex: "entry", render: money }];
  const table = { size: "small" as const, scroll: { x: "max-content" }, pagination: { pageSize: 8, showSizeChanger: false } };
  return <Card size="small"><Tabs items={[
    { key: "positions", label: `虚拟持仓 (${positions.length})`, children: <Table {...table} rowKey="name" dataSource={positions}
      columns={[...common, { title: "止损", dataIndex: "stop", render: money }, { title: "止盈", dataIndex: "target", render: money },
        { title: "浮动盈亏", dataIndex: "unrealized", render: signed }]} /> },
    { key: "trades", label: `已平仓 (${trades.length})`, children: <Table {...table} dataSource={trades}
      rowKey={(item) => `${item.name}-${item.closed}`} columns={[...common, { title: "平仓时间", dataIndex: "closed", render: clock },
        { title: "平仓价", dataIndex: "exit_price", render: money }, { title: "原因", dataIndex: "reason", render: (reason) => exits[reason] ?? reason },
        { title: "净盈亏", dataIndex: "net", render: signed }]} /> },
    { key: "decisions", label: "信号与过滤", children: <Table {...table} dataSource={[...(data.decisions ?? [])].reverse()}
      rowKey={(item) => `${item.name}-${item.ts}`} columns={[{ title: "信号时间", dataIndex: "ts", render: clock }, common[0],
        { title: "方向", dataIndex: "direction", render: direction }, { title: "处理结果 · 最近 480 条", dataIndex: "reason", render: (value) => reasons[value] ?? value }]} /> },
  ]} /></Card>;
}

export default function StrategyLab() {
  const { overview } = useSnapshot();
  const [data, setData] = useState<Lab>();
  const [error, setError] = useState(false);
  const [stale, setStale] = useState(false);
  useEffect(() => {
    if (!data) return;
    const timer = window.setTimeout(() => setStale(true), (data.cursor + 150) * 1000 - Date.now());
    return () => window.clearTimeout(timer);
  }, [data]);
  const next = useRef(0);
  const request = useRef<AbortController | null>(null);
  const load = useCallback(async () => {
    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    next.current = Date.now() + 15000;
    try {
      const response = await fetch("/lab-snapshot", { signal: controller.signal, cache: "no-store" });
      if (!response.ok) throw new Error();
      const snapshot: Lab = await response.json();
      if (!controller.signal.aborted) {
        setData((previous) => previous?.cursor === snapshot.cursor ? previous : snapshot);
        setStale(Date.now() / 1000 - snapshot.cursor > 150);
        setError(false);
      }
    } catch {
      if (!controller.signal.aborted) setError(true);
    }
  }, []);
  useEffect(() => {
    const onVisible = () => { if (!document.hidden) void load(); };
    document.addEventListener("visibilitychange", onVisible);
    onVisible();
    return () => {
      document.removeEventListener("visibilitychange", onVisible);
      request.current?.abort();
    };
  }, [load]);
  useEffect(() => {
    if (overview && !document.hidden && Date.now() >= next.current) void load();
  }, [overview, load]);
  return <div className="page-wrap" style={{ display: "grid", gap: 16, fontVariantNumeric: "tabular-nums" }}>
    <Space wrap>
      <Typography.Title style={{ margin: 0 }} level={3}>策略实验室</Typography.Title>
      <Tag color="blue">BTC / USDT · TESTNET · 只读</Tag>
      <Button icon={<ReloadOutlined />} onClick={() => void load()}>刷新</Button>
    </Space>
    {error && <Alert type="warning" showIcon title="影子账本暂不可用，请检查本机影子进程。已有数据为上次快照。" />}
    {!data && !error && <Spin />}
    {data && <>
      <Space wrap size="middle">
        <Badge status={stale || error ? "warning" : "success"} text={error ? "读取失败" : stale ? "数据延迟" : "数据正常"} />
        <span>更新 {clock(data.cursor)}</span><span>已观察 {data.observed_minutes} 分钟</span>
        {data.price != null && <strong>BTC {money(data.price)}</strong>}
        <span>15m 环境 {trend(data.filters.regime)} · 1h {trend(data.filters.hourly)} · 4h {trend(data.filters.four_hour)}</span>
      </Space>
      <Row gutter={[16, 16]}>{names.filter((name) => data.accounts[name]).map((name) => <Col xs={24} lg={12} key={name}><Summary data={data} name={name} /></Col>)}</Row>
      <Curve points={data.history ?? []} />
      <Records data={data} />
      <Typography.Text type="secondary">各组独立虚拟账户从 2,000 USDT 起算，不向交易所下单。权益含浮盈亏，胜率与利润因子仅统计已平仓交易；净盈亏已扣手续费及滑点，不含资金费。B 要求 15m、1h、4h 全部同向，C 只需两个同向。D 沿用 A 入场，分钟收盘浮盈达到入场价的 0.8% 后按最佳收盘价回撤 0.4% 移动保护，下一分钟生效。</Typography.Text>
    </>}
  </div>;
}
