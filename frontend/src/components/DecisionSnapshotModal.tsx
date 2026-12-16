import { useState, type ReactNode } from "react";
import { Modal, Progress, Tag, Tooltip, theme } from "antd";
import { formatDateTime } from "../utils/datetime";
import { fmtPct, fmtPrice, fmtPriceAuto } from "../utils/number";
import {
  AI_STATUS_LABEL,
  RISK_REASON_LABEL,
  FINAL_ACTION_LABEL,
  FINAL_ACTION_TONE,
  SIGNAL_LABEL,
  SIGNAL_REASON_LABEL,
  TONE_COLOR,
  TRIGGER_SOURCE_LABEL,
  label,
  splitReason,
  type Tone,
} from "../utils/labels";

/**
 * 决策快照弹窗。
 *
 * 原来这里是一整块 `JSON.stringify`：字段名是 `indicators_snapshot` / `ai_approved`，
 * 价格带 12 位小数，看不出这次到底"走到哪一步、为什么停"。
 *
 * 现在按一次决策的实际链路分层：
 *
 *  1. 结论条 —— `final_action` 的中文名 + 一句话说明 + 时间；
 *  2. 链路 —— 信号 → AI → 风控 → 动作，灰色的那格就是没走到的环节；
 *  3. AI 研判 —— 结论、置信度条、模型信息、完整理由；
 *  4. 风控校验 —— 通过/拦截 + 原因（代码翻中文，悬停可看原码）；
 *  5. 指标快照 —— 策略信号是固定字段，逐个带含义解释；新闻窗口/持仓动作是另一套键，
 *     用通用键值表兜底；
 *  6. 原始数据折叠在底部，全量字段不丢。
 *
 * 快照来源不止一种（`trading_orchestrator` 写指标、`news_intel` 写窗口与持仓动作、
 * `position_closer` 写盈亏），所以所有取值都按"有就显示、没有就不编造"处理。
 */

type Props = {
  /** `audit_logs` 的一行；null 表示关闭。 */
  snap: any | null;
  onClose: () => void;
};

/** `final_action` 之后补一句人话：为什么是这个结果。 */
const FINAL_ACTION_HINT: Record<string, string> = {
  ORDER_PLACED: "已通过 AI 与风控，委托已提交。",
  AI_REJECTED: "AI 研判否决，未提交委托。",
  RISK_REJECTED: "风控校验未通过，未提交委托。",
  REVERSE_EXIT: "收到反向信号，先平掉原仓位，本轮不开新仓。",
  NO_SIGNAL: "本轮没有产生交易信号，只记录了指标。",
  POSITION_CLOSED: "仓位已平掉。",
  POSITION_REDUCED: "仓位按比例减掉一部分。",
  LOCAL_STOP_TRIGGERED: "本地止损触发，已平仓。",
  LOCAL_TP_TRIGGERED: "本地止盈触发，已平仓。",
  NEWS_WINDOW_ENTER: "消息面事件窗开启，按规则收紧防守。",
  NEWS_WINDOW_EXIT: "消息面事件窗已结束。",
  NEWS_WINDOW_RELEASE: "消息面事件窗被人工解除。",
  NEWS_WINDOW_REDUCE: "事件窗内按比例减仓。",
  NEWS_WINDOW_TIGHTEN: "事件窗内收紧止损价。",
  NEWS_COOLDOWN_ENTER: "进入新闻冷却期，暂停新开仓。",
};

/** 策略指标快照（`compute_snapshot`）的已知键；其余键走兜底渲染，不丢字段。 */
const INDICATOR_KEYS = new Set([
  "ready",
  "reason",
  "count",
  "close",
  "ema_fast",
  "ema_slow",
  "atr",
  "rsi",
  "volume",
  "volume_ma",
  "boll_lower",
  "boll_mid",
  "boll_upper",
  "recent_returns_pct",
]);

/** 非策略快照里的键 → 中文名（新闻窗口、持仓动作、平仓结算）。未收录的原样显示键名。 */
const SNAPSHOT_KEY_LABEL: Record<string, string> = {
  window_id: "新闻窗口",
  news_id: "新闻条目",
  minutes: "冷却时长（分钟）",
  category: "新闻分类",
  cancel_open_orders: "撤销挂单",
  rules: "生效规则",
  reason: "原因",
  extensions: "延长次数",
  merged_from: "合并来源",
  cut: "本轮减仓量",
  remain: "剩余持仓",
  target_qty: "目标持仓",
  client_order_id: "委托号",
  attempt: "尝试次数",
  old_stop: "原止损价",
  new_stop: "新止损价",
  atr: "ATR",
  mark: "标记价",
  stop_version: "止损版本",
  position_id: "仓位 ID",
  entry_price: "开仓价",
  exit_price: "平仓价",
  quantity: "数量",
  multiplier: "合约乘数",
  entry_fee: "开仓手续费",
  funding: "资金费",
  pnl: "本轮盈亏",
  reduce_result: "减仓结果",
  tighten_result: "收紧结果",
  baseline_atr: "基准 ATR",
};

/** 一行「名称 — 值」。放在模块作用域：渲染期新建组件会被 react-hooks 规则拦下。 */
function KV({ name, hint, children }: { name: ReactNode; hint?: string; children: ReactNode }) {
  const { token } = theme.useToken();
  return (
    <div
      style={{
        display: "flex",
        alignItems: "baseline",
        justifyContent: "space-between",
        gap: 12,
        padding: "3px 0",
        fontSize: 12,
      }}
    >
      <span style={{ color: token.colorTextSecondary, whiteSpace: "nowrap" }}>
        {hint ? (
          <Tooltip title={hint}>
            <span style={{ borderBottom: `1px dashed ${token.colorBorder}`, cursor: "help" }}>{name}</span>
          </Tooltip>
        ) : (
          name
        )}
      </span>
      <span style={{ color: token.colorText, textAlign: "right", wordBreak: "break-all" }}>{children}</span>
    </div>
  );
}

/** 小标题 + 内容块。 */
function Section({ title, extra, children }: { title: string; extra?: ReactNode; children: ReactNode }) {
  const { token } = theme.useToken();
  return (
    <div style={{ marginTop: 14 }}>
      <div style={{ display: "flex", alignItems: "center", gap: 8, marginBottom: 6 }}>
        <span style={{ fontSize: 12, fontWeight: 600, color: token.colorText }}>{title}</span>
        {extra}
      </div>
      {children}
    </div>
  );
}

/** 决策链路上的一格：「信号 / AI / 风控 / 动作」。 */
function Pill({ name, children }: { name: string; children: ReactNode }) {
  const { token } = theme.useToken();
  return (
    <div
      style={{
        flex: 1,
        padding: "5px 6px",
        borderRadius: 6,
        textAlign: "center",
        background: token.colorFillQuaternary,
        border: `1px solid ${token.colorBorderSecondary}`,
      }}
    >
      <div style={{ fontSize: 11, color: token.colorTextTertiary }}>{name}</div>
      <div style={{ fontSize: 12, fontWeight: 600, marginTop: 1 }}>{children}</div>
    </div>
  );
}

function Arrow() {
  const { token } = theme.useToken();
  return <span style={{ alignSelf: "center", color: token.colorTextQuaternary, fontSize: 12 }}>›</span>;
}

/** 灰色 / 着色文字：用于「未参与」这类刻意淡化，以及方向、盈亏这类要抢眼的字。 */
function Dim({ children }: { children: ReactNode }) {
  const { token } = theme.useToken();
  return <span style={{ color: token.colorTextTertiary }}>{children}</span>;
}

/** 判定：布尔值给中文与颜色，null 表示这一步根本没发生（不要显示成"否决"）。 */
function Verdict({
  value,
  on,
  off,
  offColor = "#d97706",
}: {
  value: unknown;
  on: string;
  off: string;
  offColor?: string;
}) {
  if (value == null) return <Dim>未参与</Dim>;
  return value ? (
    <span style={{ color: "#16a34a", fontWeight: 600 }}>{on}</span>
  ) : (
    <span style={{ color: offColor, fontWeight: 600 }}>{off}</span>
  );
}

/**
 * 风控 / 平仓原因文本。
 *
 * 这一列既可能是纯代码（`KILL_SWITCH`），也可能带参数（`STOP_LOSS_LOCAL pnl=-1.2285`、
 * `severity=A`）。代码部分翻成中文，后面的参数原样保留——两者都不丢。
 */
function ReasonText({ value }: { value: string }) {
  const { token } = theme.useToken();
  const { head, rest, text } = splitReason(value);
  if (!text) {
    // 未收录的多是“键=值”这种说明，原样给更准确。
    return (
      <span style={{ fontFamily: "ui-monospace, SFMono-Regular, Menlo, monospace" }}>{head + rest}</span>
    );
  }
  return (
    <span title={value}>
      {text}
      {rest ? (
        <span
          style={{
            marginInlineStart: 6,
            fontFamily: "ui-monospace, SFMono-Regular, Menlo, monospace",
            color: token.colorTextTertiary,
          }}
        >
          {rest.trim()}
        </span>
      ) : null}
    </span>
  );
}

/** 原始 JSON 兜底：未知结构照样能看，但默认收起。 */
function RawBlock({ value, maxHeight = 220 }: { value: unknown; maxHeight?: number }) {
  const { token } = theme.useToken();
  return (
    <pre
      style={{
        margin: "6px 0 0",
        padding: 8,
        maxHeight,
        overflow: "auto",
        fontSize: 11,
        lineHeight: 1.5,
        background: token.colorFillQuaternary,
        border: `1px solid ${token.colorBorderSecondary}`,
        borderRadius: 6,
        whiteSpace: "pre-wrap",
        wordBreak: "break-all",
      }}
    >
      {JSON.stringify(value, null, 2)}
    </pre>
  );
}

/** 快照里的一个值：布尔给中文，数字裁掉浮点尾巴，对象/数组交给 JSON。 */
function Scalar({ value }: { value: unknown }) {
  if (value === null || value === undefined || value === "") return <Dim>—</Dim>;
  if (typeof value === "boolean") return <>{value ? "是" : "否"}</>;
  if (typeof value === "number") return <>{fmtPrice(value)}</>;
  if (typeof value === "string") {
    const t = value.trim();
    return <>{/^-?\d+(\.\d+)?$/.test(t) ? fmtPrice(t) : value}</>;
  }
  return <RawBlock value={value} maxHeight={140} />;
}

/** RSI 区域：常规 70/30 阈值，只做展示提示，不参与任何判断。 */
function rsiZone(v: number): { text: string; color?: string } {
  if (!Number.isFinite(v)) return { text: "—" };
  if (v >= 70) return { text: "超买", color: "orange" };
  if (v <= 30) return { text: "超卖", color: "blue" };
  return { text: "中性" };
}

/** 策略指标快照：`compute_snapshot` 的固定字段，逐个解释含义。 */
function IndicatorPanel({ ind }: { ind: Record<string, any> }) {
  const { token } = theme.useToken();
  const close = Number(ind.close);
  const emaFast = Number(ind.ema_fast);
  const emaSlow = Number(ind.ema_slow);
  const atr = Number(ind.atr);
  const rsi = Number(ind.rsi);
  const volume = Number(ind.volume);
  const volumeMa = Number(ind.volume_ma);
  const bollUpper = Number(ind.boll_upper);
  const bollMid = Number(ind.boll_mid);
  const bollLower = Number(ind.boll_lower);

  // 指标缺失时不要用 false 比较编出一个结论——直接给 "—"。
  const maReady = [close, emaFast, emaSlow].every(Number.isFinite);
  const bollReady = [close, bollUpper, bollMid, bollLower].every(Number.isFinite);

  const arrangement = !maReady
    ? { text: "—", color: token.colorTextSecondary }
    : close > emaFast && emaFast > emaSlow
      ? { text: "多头排列", color: "#26a69a" }
      : close < emaFast && emaFast < emaSlow
        ? { text: "空头排列", color: "#ef5350" }
        : { text: "交织", color: token.colorTextSecondary };

  const bollPos = !bollReady
    ? "—"
    : close > bollUpper
      ? "升破上轨"
      : close < bollLower
        ? "跌破下轨"
        : close >= bollMid
          ? "中轨上方"
          : "中轨下方";

  const zone = rsiZone(rsi);
  const volRatio = volumeMa > 0 ? volume / volumeMa : NaN;
  const atrPct = close > 0 ? (atr / close) * 100 : NaN;
  const returns: number[] = Array.isArray(ind.recent_returns_pct) ? ind.recent_returns_pct.map(Number) : [];

  return (
    <>
      <div style={{ display: "flex", alignItems: "baseline", gap: 8, marginBottom: 4 }}>
        <span style={{ fontSize: 20, fontWeight: 600 }}>{fmtPriceAuto(ind.close)}</span>
        <span style={{ fontSize: 11, color: token.colorTextTertiary }}>触发时收盘价</span>
      </div>
      <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", columnGap: 24 }}>
        <KV name="EMA 快线">{fmtPriceAuto(ind.ema_fast)}</KV>
        <KV name="EMA 慢线">{fmtPriceAuto(ind.ema_slow)}</KV>
        <KV name="均线排列" hint="收盘价与快慢线的相对位置：多头排列 = 收盘 > 快线 > 慢线">
          <span style={{ color: arrangement.color }}>{arrangement.text}</span>
        </KV>
        <KV name="RSI" hint="相对强弱指标，常规 70 以上算超买、30 以下算超卖">
          {fmtPrice(ind.rsi, 2)}
          {zone.color ? (
            <Tag color={zone.color} style={{ marginInlineStart: 6 }}>
              {zone.text}
            </Tag>
          ) : (
            <span style={{ marginInlineStart: 6, color: token.colorTextTertiary }}>{zone.text}</span>
          )}
        </KV>
        <KV name="ATR" hint="平均真实波幅，止损/止盈距离通常按它的倍数算">
          {fmtPriceAuto(ind.atr)}
        </KV>
        <KV name="ATR 占价" hint="ATR ÷ 收盘价，衡量相对波动大小">
          {Number.isFinite(atrPct) ? `${atrPct.toFixed(2)}%` : "—"}
        </KV>
        <KV name="布林上轨">{fmtPriceAuto(ind.boll_upper)}</KV>
        <KV name="布林中轨">{fmtPriceAuto(ind.boll_mid)}</KV>
        <KV name="布林下轨">{fmtPriceAuto(ind.boll_lower)}</KV>
        <KV name="价格位置" hint="收盘价相对布林带的位置">{bollPos}</KV>
        <KV name="成交量（最新 K 线）">{fmtPrice(ind.volume, 2)}</KV>
        <KV name="20 根均量" hint="成交量近 20 根的均值，用来判断放量还是缩量">
          {fmtPrice(ind.volume_ma, 2)}
          {Number.isFinite(volRatio) ? (
            <span style={{ marginInlineStart: 6, color: token.colorTextTertiary }}>×{volRatio.toFixed(2)}</span>
          ) : null}
        </KV>
      </div>
      {returns.length > 0 && (
        <div style={{ marginTop: 6 }}>
          <span style={{ fontSize: 12, color: token.colorTextSecondary }}>近 5 根涨跌幅</span>
          <div style={{ display: "flex", gap: 6, marginTop: 3, flexWrap: "wrap" }}>
            {returns.map((r, i) => (
              <span
                key={i}
                style={{
                  fontSize: 12,
                  padding: "1px 6px",
                  borderRadius: 4,
                  background: token.colorFillQuaternary,
                  color: r > 0 ? "#26a69a" : r < 0 ? "#ef5350" : token.colorTextTertiary,
                }}
              >
                {fmtPct(r)}
              </span>
            ))}
          </div>
        </div>
      )}
    </>
  );
}

/** 策略快照里不认识的键：照实列出，不隐藏也不猜。 */
function ExtraFields({ ind }: { ind: Record<string, any> }) {
  const { token } = theme.useToken();
  const extras = Object.entries(ind).filter(([k, v]) => !INDICATOR_KEYS.has(k) && v !== undefined);
  if (extras.length === 0) return null;
  return (
    <div style={{ marginTop: 8 }}>
      <div style={{ fontSize: 11, color: token.colorTextTertiary, marginBottom: 2 }}>其他附带字段</div>
      {extras.map(([k, v]) => (
        <KV key={k} name={k}>
          <Scalar value={v} />
        </KV>
      ))}
    </div>
  );
}

/** 新闻窗口 / 持仓动作那套快照：键不固定，用键值表兜底。 */
function GenericSnapshot({ ind }: { ind: Record<string, any> }) {
  const { token } = theme.useToken();
  const entries = Object.entries(ind).filter(([, v]) => v !== undefined);
  if (entries.length === 0) return <Dim>这条记录没有附带字段。</Dim>;
  return (
    <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", columnGap: 24 }}>
      {entries.map(([k, v]) => {
        const nested = v !== null && typeof v === "object";
        return (
          <div key={k} style={nested ? { gridColumn: "1 / -1" } : undefined}>
            <KV name={SNAPSHOT_KEY_LABEL[k] ?? k} hint={SNAPSHOT_KEY_LABEL[k] ? undefined : k}>
              {k === "pnl" && Number(v) !== 0 ? (
                <span style={{ color: Number(v) < 0 ? "#ff7875" : "#73d13d" }}>{fmtPrice(v, 4)}</span>
              ) : (
                <Scalar value={v} />
              )}
            </KV>
            {nested && <RawBlock value={v} maxHeight={140} />}
          </div>
        );
      })}
      <div style={{ gridColumn: "1 / -1", marginTop: 4, fontSize: 11, color: token.colorTextTertiary }}>
        这段快照由新闻情报 / 持仓动作写入，字段随动作类型变化；未翻译的键原样显示，便于回查。
      </div>
    </div>
  );
}

export default function DecisionSnapshotModal({ snap, onClose }: Props) {
  const { token } = theme.useToken();
  const [rawOpen, setRawOpen] = useState(false);

  const action = snap?.final_action == null ? "" : String(snap.final_action);
  const tone: Tone = FINAL_ACTION_TONE[action] ?? "muted";

  const ind: Record<string, any> | null =
    snap?.indicators_snapshot && typeof snap.indicators_snapshot === "object" ? snap.indicators_snapshot : null;
  // 有 `ready` 键就是策略指标快照；新闻窗口/持仓动作没有这个键。
  const isStrategySnapshot = Boolean(ind && "ready" in ind);
  const indicatorReady = isStrategySnapshot && ind?.ready === true;

  const signalText = label(SIGNAL_LABEL, snap?.signal_direction);
  const signalColor =
    signalText === "做多" ? "#26a69a" : signalText === "做空" ? "#ef5350" : token.colorTextSecondary;

  const aiText =
    snap?.ai_approved === true ? (
      <span style={{ color: "#16a34a" }}>通过</span>
    ) : snap?.ai_approved === false ? (
      <span style={{ color: "#d97706" }}>否决</span>
    ) : snap?.ai_status ? (
      <span style={{ color: token.colorTextSecondary }}>{label(AI_STATUS_LABEL, snap.ai_status)}</span>
    ) : (
      <Dim>未参与</Dim>
    );

  const riskText =
    snap?.risk_approved === true ? (
      <span style={{ color: "#16a34a" }}>通过</span>
    ) : snap?.risk_approved === false ? (
      <span style={{ color: "#dc2626" }}>拦截</span>
    ) : (
      <Dim>未参与</Dim>
    );

  const hasAi = snap?.ai_approved != null || Boolean(snap?.ai_status) || Boolean(snap?.ai_reasoning);
  // AI 否决 / 无信号这两条分支根本不会跑 `RiskGuard`，但它们也会把 `risk_approved` 写成 false。
  // 直接当成“风控拦截”等于凭空多一个拦截来源，所以按 `final_action` 校正。
  const riskNotReached = action === "AI_REJECTED" || action === "NO_SIGNAL";
  const riskStage = riskNotReached ? <Dim>未进入</Dim> : riskText;
  const hasRisk = !riskNotReached && (snap?.risk_approved != null || Boolean(snap?.risk_reason));
  const confidence = Number(snap?.ai_confidence);

  return (
    <Modal
      open={Boolean(snap)}
      onCancel={onClose}
      onOk={onClose}
      width={720}
      // AI 理由 + 原始数据展开后会把弹窗拉得很长；限制高度，内部滚动，按钮不被顶出屏幕。
      styles={{ body: { maxHeight: "calc(100vh - 230px)", overflowY: "auto" } }}
      title={
        <span>
          决策快照
          {snap?.symbol ? (
            <span style={{ fontSize: 12, fontWeight: 400, color: token.colorTextTertiary, marginInlineStart: 8 }}>
              {snap.symbol} · #{snap.id}
            </span>
          ) : null}
        </span>
      }
    >
      {snap && (
        <div style={{ fontSize: 12 }}>
          {/* 结论：这次决策最后停在哪 */}
          <div
            style={{
              display: "flex",
              alignItems: "center",
              gap: 8,
              padding: "8px 10px",
              borderRadius: 6,
              background: token.colorFillQuaternary,
            }}
          >
            <Tag color={TONE_COLOR[tone]} title={action} style={{ marginInlineEnd: 0 }}>
              {label(FINAL_ACTION_LABEL, action)}
            </Tag>
            <span style={{ color: token.colorTextSecondary }}>{FINAL_ACTION_HINT[action] ?? ""}</span>
            <span style={{ marginInlineStart: "auto", color: token.colorTextTertiary, whiteSpace: "nowrap" }}>
              {formatDateTime(snap.created_at)}
            </span>
          </div>

          {/* 链路：哪一格是灰的，就是没走到的环节 */}
          <div style={{ display: "flex", alignItems: "stretch", gap: 6, marginTop: 10 }}>
            <Pill name="信号">
              <span style={{ color: signalColor }}>{signalText}</span>
            </Pill>
            <Arrow />
            <Pill name="AI">{aiText}</Pill>
            <Arrow />
            <Pill name="风控">{riskStage}</Pill>
            <Arrow />
            <Pill name="动作">
              <span>{label(FINAL_ACTION_LABEL, action)}</span>
            </Pill>
          </div>

          <div style={{ marginTop: 6, fontSize: 11, color: token.colorTextTertiary }}>
            触发来源：{label(TRIGGER_SOURCE_LABEL, snap.trigger_source)}
            {snap.strategy_id != null ? ` · 策略 #${snap.strategy_id}` : ""}
            {snap.run_id ? ` · 运行 ${snap.run_id}` : ""}
          </div>

          {/* AI 研判 */}
          <Section
            title="AI 研判"
            extra={
              snap.ai_status ? (
                <Tag title={snap.ai_status} style={{ marginInlineEnd: 0 }}>
                  {label(AI_STATUS_LABEL, snap.ai_status)}
                </Tag>
              ) : null
            }
          >
            {hasAi ? (
              <>
                <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", columnGap: 24 }}>
                  <KV name="最终结论">
                    <Verdict value={snap.ai_approved} on="通过" off="否决" />
                  </KV>
                  <KV
                    name="置信度"
                    hint="模型自评的把握程度（0-100%）。低置信度不代表判断错误，但通常会被风控收紧。"
                  >
                    {Number.isFinite(confidence) ? (
                      <span style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
                        <Progress
                          percent={Math.round(confidence * 100)}
                          size="small"
                          showInfo={false}
                          strokeColor={confidence >= 0.7 ? "#16a34a" : confidence >= 0.5 ? "#d97706" : "#dc2626"}
                          style={{ width: 90, margin: 0 }}
                        />
                        {Math.round(confidence * 100)}%
                      </span>
                    ) : (
                      <Dim>—</Dim>
                    )}
                  </KV>
                  <KV name="来源">{snap.ai_source || <Dim>—</Dim>}</KV>
                  <KV name="模型">
                    {snap.ai_model || <Dim>—</Dim>}
                    {snap.ai_provider ? (
                      <span style={{ marginInlineStart: 6, color: token.colorTextTertiary }}>
                        （{snap.ai_provider}）
                      </span>
                    ) : null}
                  </KV>
                </div>
                {ind?.ai_failure?.code && (
                  <KV name="调用失败">
                    {label(AI_STATUS_LABEL, ind.ai_failure.code)} · {ind.ai_failure.latency_ms} ms
                  </KV>
                )}
                {snap.ai_reasoning ? (
                  <div
                    style={{
                      marginTop: 6,
                      padding: "8px 10px",
                      borderRadius: 6,
                      maxHeight: 160,
                      overflow: "auto",
                      lineHeight: 1.7,
                      background: token.colorFillQuaternary,
                      border: `1px solid ${token.colorBorderSecondary}`,
                      whiteSpace: "pre-wrap",
                    }}
                  >
                    {snap.ai_reasoning}
                  </div>
                ) : (
                  <div style={{ marginTop: 6 }}>
                    <Dim>本次没有留下 AI 理由文本。</Dim>
                  </div>
                )}
              </>
            ) : (
              <Dim>这一步没有调用 AI（例如无信号、或该动作由新闻情报 / 持仓监控直接执行）。</Dim>
            )}
          </Section>

          {/* 风控校验 */}
          <Section title="风控校验">
            {hasRisk ? (
              <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", columnGap: 24 }}>
                <KV name="结果">
                  <Verdict value={snap.risk_approved} on="通过" off="拦截" offColor="#dc2626" />
                </KV>
                <KV name="原因">
                  {snap.risk_reason ? <ReasonText value={String(snap.risk_reason)} /> : <Dim>未记录原因</Dim>}
                </KV>
                {ind?.capacity_check?.limit && (
                  <KV name="限制项">{label(RISK_REASON_LABEL, ind.capacity_check.limit)}</KV>
                )}
                {ind?.capacity_check?.remaining != null && (
                  <KV name="剩余 / 最少需要 (USDT)">
                    {Number(ind.capacity_check.remaining).toFixed(4)} / {Number(ind.capacity_check.minimum_notional).toFixed(4)}
                  </KV>
                )}
              </div>
            ) : (
              <Dim>
                {riskNotReached
                  ? action === "AI_REJECTED"
                    ? "AI 已否决，本轮回调没有进入风控校验（快照里的 risk_approved=false 只是“未获准交易”）。"
                    : "本轮无信号，没有进入风控校验。"
                  : "这一步没有跑风控校验。"}
              </Dim>
            )}
          </Section>

          {/* 指标 / 快照 */}
          <Section
            title={isStrategySnapshot ? "指标快照" : "动作快照"}
            extra={
              isStrategySnapshot ? (
                indicatorReady ? null : (
                  <Tag color="orange" style={{ marginInlineEnd: 0 }}>
                    指标未就绪
                  </Tag>
                )
              ) : null
            }
          >
            {ind == null ? (
              <Dim>这条记录没有附带快照。</Dim>
            ) : isStrategySnapshot ? (
              indicatorReady ? (
                <>
                  <IndicatorPanel ind={ind} />
                  <ExtraFields ind={ind} />
                </>
              ) : (
                <>
                  <div style={{ color: token.colorTextSecondary }}>
                    {ind.reason
                      ? label(SIGNAL_REASON_LABEL, ind.reason)
                      : "K 线不足，指标尚未就绪"}
                    {ind.count != null ? `（当前 ${ind.count} 根，至少需要 30 根）` : ""}
                  </div>
                  <RawBlock value={ind} maxHeight={120} />
                </>
              )
            ) : (
              <GenericSnapshot ind={ind} />
            )}
          </Section>

          <a
            style={{ display: "inline-block", marginTop: 14, fontSize: 12, color: token.colorTextTertiary }}
            onClick={() => setRawOpen((v) => !v)}
          >
            {rawOpen ? "收起原始数据" : "原始数据"}
          </a>
          {rawOpen && <RawBlock value={snap} maxHeight={260} />}
        </div>
      )}
    </Modal>
  );
}
