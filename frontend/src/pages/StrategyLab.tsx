import { useCallback, useEffect, useRef, useState } from "react";
import { Alert, Badge, Button, Card, Col, Row, Segmented, Space, Spin, Table, Tabs, Tag, Typography } from "antd";
import { ReloadOutlined } from "@ant-design/icons";
import { createChart, type UTCTimestamp } from "lightweight-charts";
import { useSnapshot } from "../state/SnapshotContext";

const names = ["original", "filtered", "relaxed", "trailing", "adaptive", "wide"] as const;
type Name = (typeof names)[number];
type Groups<T> = Record<Name, T>;
type Position = { side: string; opened: number; entry: number; qty: number; stop: number; target: number; fee: number; trailing_active?: boolean; mfe?: number };
type Trade = Position & { closed: number; exit_price: number; net: number; reason: string; exit_fee?: number; slippage?: number; giveback?: number | null };
type Account = { cash: number; position: Position | null; trades: Trade[]; max_drawdown: number };
type Point = Partial<Groups<number>> & { ts: number };
type Decision = { name: Name; ts: number; direction: string; reason: string };
type Lab = {
  start: number; starts?: Groups<number>; cursor: number; observed_minutes: number; price?: number; accounts: Groups<Account>;
  equity: Groups<number>; signals: Groups<number>; history?: Point[]; decisions?: Decision[];
  params: Groups<{ ema_fast: number; ema_slow: number }>;
  filters: { regime: number; hourly: number; four_hour: number; adaptive_regime?: number };
  controls?: { start: number; rejected: Partial<Groups<Account>>; paired: Partial<Groups<Account>> };
};
const colors = { original: "#2664db", filtered: "#008679", relaxed: "#b76008", trailing: "#7945bc", adaptive: "#c03965", wide: "#38801a" };
const labels = { original: "A 原版", filtered: "B 严格过滤", relaxed: "C 宽松过滤", trailing: "D 移动止盈", adaptive: "E 小时主导", wide: "F 宽幅保护" };
const exits: Record<string, string> = { TP: "止盈", SL: "止损", TRAIL: "移动保护退出" };
const reasons: Record<string, string> = {
  votes: "三个周期中同向不足两个",
  higher_opposite: "4 小时趋势反向", local_opposite: "15 分钟环境反向（ADX 15）",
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
      <Typography.Text type="secondary">{first ? `括号内为自 ${clock(first.ts)} 起的同期权益变化（北京时间，含既有持仓）` : "等待六组共同采样"}</Typography.Text>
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

const optionalMoney = (value?: number | null) => value == null ? "—" : money(value);

function Controls({ data }: { data: Lab }) {
  const controls = data.controls;
  if (!controls) return null;
  const total = (trades: Trade[]) => signed(trades.reduce((sum, trade) => sum + trade.net, 0));
  const baseline = new Map(data.accounts.original.trades.map((trade) => [trade.opened, trade]));
  return <Card size="small" title={`独立对照 · ${clock(controls.start)} 起 · 不计入六组权益`}>
    <Typography.Paragraph>被趋势过滤的信号单独模拟，每组一次仅持一仓，沿用原撮合和冷却规则。以下仅统计已平仓净收益（USDT）。</Typography.Paragraph>
    <Space wrap size="large">{names.map((name) => {
      const account = controls.rejected[name];
      if (!account) return null;
      const trades = account.trades;
      return <span key={name}>{label(name)} · {trades.length} 笔 / {trades.filter((trade) => trade.net > 0).length} 胜 · {trades.length ? total(trades) : "—"}{account.position && "（另有持仓）"}</span>;
    })}</Space>
    <Typography.Paragraph style={{ marginTop: 12 }}>复制 A 的入场价与张数，仅替换退出规则。只比较双方均已平仓的交易，回吐按曾盈利的交易合计。</Typography.Paragraph>
    {(["trailing", "wide"] as const).map((name) => {
      const paired = (controls.paired[name]?.trades ?? []).filter((trade) => baseline.has(trade.opened));
      const originals = paired.map((trade) => baseline.get(trade.opened)!);
      const summary = (trades: Trade[]) => `${total(trades)} · 回吐 ${money(trades.reduce((sum, trade) => sum + (trade.giveback ?? 0), 0))} · 盈转亏 ${trades.filter((trade) => trade.mfe && trade.net < 0).length} 笔`;
      return <div key={name}>{label(name)} · {paired.length ? `${paired.length} 对：${summary(paired)} ｜ A：${summary(originals)}` : "等待配对平仓"}</div>;
    })}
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
        { title: "浮动盈亏", dataIndex: "unrealized", render: signed }, { title: "最大浮盈", dataIndex: "mfe", render: optionalMoney }]} /> },
    { key: "trades", label: `已平仓 (${trades.length})`, children: <Table {...table} dataSource={trades}
      rowKey={(item) => `${item.name}-${item.closed}`} columns={[...common, { title: "平仓时间", dataIndex: "closed", render: clock },
        { title: "平仓价", dataIndex: "exit_price", render: money }, { title: "原因", dataIndex: "reason", render: (reason) => exits[reason] ?? reason },
        { title: "净盈亏", dataIndex: "net", render: signed }, { title: "最大浮盈", dataIndex: "mfe", render: optionalMoney },
        { title: "浮盈回吐", dataIndex: "giveback", render: optionalMoney }]} /> },
    { key: "decisions", label: "信号与过滤", children: <Table {...table} dataSource={[...(data.decisions ?? [])].reverse()}
      rowKey={(item) => `${item.name}-${item.ts}`} columns={[{ title: "信号时间", dataIndex: "ts", render: clock }, common[0],
        { title: "方向", dataIndex: "direction", render: direction }, { title: "处理结果 · 最近 720 条", dataIndex: "reason", render: (value) => reasons[value] ?? value }]} /> },
  ]} /></Card>;
}

type MomentumPosition = { sign: number; entry: number; qty: number; stop: number; opened: number };
type Momentum = {
  start: number; cursor: number; heartbeat: number; equity: number; net: number; fees: number; funding: number;
  current_dd_pct: number; dd_pct: number; risk: number; max_losses: number; wins: number; underwater_days: number;
  prices: Record<string, number>; change_pct: Record<string, number>; positions: Record<string, MomentumPosition>;
  trades: (MomentumPosition & { symbol: string; closed: number; exit: number; reason: string; net: number })[];
};

function MomentumReport() {
  const [data, setData] = useState<Momentum>();
  const [error, setError] = useState(false);
  const [now, setNow] = useState(() => Date.now() / 1000);
  useEffect(() => {
    const controller = new AbortController();
    async function refresh() {
      if (document.hidden) return;
      try {
        const response = await fetch("/lab-momentum", { signal: controller.signal, cache: "no-store" });
        if (!response.ok) throw new Error();
        setData(await response.json());
        setError(false);
      } catch {
        if (!controller.signal.aborted) setError(true);
      }
      setNow(Date.now() / 1000);
    }
    void refresh();
    const timer = window.setInterval(refresh, 30000);
    document.addEventListener("visibilitychange", refresh);
    return () => {
      controller.abort();
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", refresh);
    };
  }, []);
  if (!data) return error ? <Alert type="warning" title="H 60 日动量报告不可用，请检查独立模拟进程。" /> : <Spin />;
  const stale = now - data.heartbeat > 180 || now - data.cursor > 14400 + 180;
  const metrics = [
    ["权益 · USDT", money(data.equity)], ["含浮盈亏净收益", `${signed(data.net)} (${(data.net / 20).toFixed(2)}%)`],
    ["当前 / 最大回撤", `${data.current_dd_pct.toFixed(2)}% / ${data.dd_pct.toFixed(2)}%`],
    ["持仓初始风险 · USDT", money(data.risk)], ["手续费 / 净资金费", `${money(data.fees)} / ${signed(data.funding)}`],
    ["平仓 / 盈利笔数", `${data.trades.length} / ${data.wins}`], ["最长连亏", `${data.max_losses} 笔`],
    ["最长未创新高", `${data.underwater_days.toFixed(1)} 天`],
  ];
  return <Card title="H · 60 日动量" extra={<Tag color="cyan">正式行情 · 仅模拟</Tag>}>
    <Space wrap>
      <Badge status={error || stale ? "warning" : "success"} text={error ? "读取失败，保留上次报告" : stale ? "更新延迟" : "监测正常"} />
      <span>起算 {clock(data.start)}</span><span>行情截至 {clock(data.cursor)}</span>
      <span>下次结算 {clock(data.cursor + 14400)}</span>
    </Space>
    <Row gutter={[12, 12]} style={{ marginBlock: 16 }}>{metrics.map(([key, value]) => <Col xs={12} lg={6} key={key}>
      <Typography.Text type="secondary">{key}</Typography.Text><div><strong>{value}</strong></div>
    </Col>)}</Row>
    {Object.entries(data.prices).map(([symbol, price]) => {
      const pos = data.positions[symbol];
      return <div key={symbol}><Space wrap><strong>{symbol}</strong><span>收盘 {money(price)}</span>
        <span>滚动 60 日 {signed(data.change_pct[symbol])}%</span>
        {pos ? <span>{pos.sign > 0 ? "多" : "空"} {pos.qty} 张 · 开仓 {money(pos.entry)} · 止损 {money(pos.stop)}</span> : <Tag>空仓</Tag>}
      </Space></div>;
    })}
    <Typography.Paragraph type="secondary" style={{ marginTop: 12 }}>
      北京时间每日 08:00 按已收盘数据判断方向，12:00 更新该笔模拟成交。每 4 小时结算止损与权益。独立 2,000 USDT，已计手续费、滑点和资金费，不与测试网排名。
    </Typography.Paragraph>
    {data.trades.length > 0 && <Table size="small" rowKey={(trade) => `${trade.symbol}-${trade.opened}`} scroll={{ x: "max-content" }}
      dataSource={[...data.trades].reverse()} pagination={{ pageSize: 5, showSizeChanger: false }} columns={[
        { title: "合约", dataIndex: "symbol" }, { title: "方向", dataIndex: "sign", render: (sign) => sign > 0 ? "多" : "空" },
        { title: "开仓时间", dataIndex: "opened", render: clock }, { title: "退出 K 线起点", dataIndex: "closed", render: clock },
        { title: "退出原因", dataIndex: "reason", render: (reason) => reason === "signal" ? "反向" : reason === "gap" ? "跳空止损" : "止损" },
        { title: "净盈亏", dataIndex: "net", render: signed },
      ]} />}
  </Card>;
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
    </Space>
    <MomentumReport />
    <Space wrap>
      <Tag color="blue">A–F · BTC / USDT · TESTNET · 只读</Tag>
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
        {data.filters.adaptive_regime != null && <span>E 组 15m 环境 {trend(data.filters.adaptive_regime)}</span>}
      </Space>
      <Row gutter={[16, 16]}>{names.filter((name) => data.accounts[name]).map((name) => <Col xs={24} lg={12} key={name}><Summary data={data} name={name} /></Col>)}</Row>
      <Curve points={data.history ?? []} />
      <Controls data={data} />
      <Records data={data} />
      <Typography.Text type="secondary">E 要求 1h 同向，4h 与 15m（ADX 门槛 15）不反向；F 沿用 A 入场，启动 1.5%，回撤 0.8%。最大浮盈取持仓分钟收盘扣开仓费后峰值与平仓净收益的较大值，最低为零；曾盈利才计算回吐。升级前已开仓的交易不补算。</Typography.Text>
      <Typography.Text type="secondary">各组独立虚拟账户从 2,000 USDT 起算，不向交易所下单。权益含浮盈亏，胜率与利润因子仅统计已平仓交易；净盈亏已扣手续费及滑点，不含资金费。B 要求 15m、1h、4h 全部同向，C 只需两个同向。D 沿用 A 入场，分钟收盘浮盈达到入场价的 0.8% 后按最佳收盘价回撤 0.4% 移动保护，下一分钟生效。</Typography.Text>
    </>}
  </div>;
}
