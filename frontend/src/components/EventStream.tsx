import { useEffect, useMemo, useState, type ReactNode } from "react";
import { Card, Empty, Segmented, Space, Tag, Timeline, Tooltip, theme } from "antd";
import {
  ArrowDownOutlined,
  ArrowUpOutlined,
  MinusOutlined,
  QuestionCircleOutlined,
  ThunderboltOutlined,
} from "@ant-design/icons";
import {
  FINAL_ACTION_LABEL,
  FINAL_ACTION_TONE,
  RISK_REASON_LABEL,
  SIGNAL_REASON_LABEL,
  label,
} from "../utils/labels";

/**
 * Live event feed, rendered in plain language.
 *
 * `bus.push_event()` stores raw internal codes (`SIGNAL` / `STRATEGY_SIGNAL` / `LOCAL_STOP`)
 * plus a `snapshot` payload. Shown verbatim those are unreadable, so every row here becomes
 * one sentence ("ETH_USDT 出现做空信号"), a clock time and the numbers that matter.
 *
 * Three readability rules:
 *  - identical events (same symbol/strategy/reason) are merged into one row with a repeat
 *    count — a running strategy re-fires the same signal every few seconds and used to push
 *    everything else off the panel;
 *  - the outcome ("AI 否决 / 风控拦截 / 已下单") comes from `overview.recent_decisions`
 *    (audit log), matched by symbol and time window, so "why is nothing opening?" is
 *    answerable here. No match → the line is simply omitted, never guessed;
 *  - unknown event types and reason codes fall through verbatim instead of being hidden.
 */

type Kind = "signal" | "exit" | "manual" | "other";

const KIND_LABEL: Record<Kind, string> = {
  signal: "信号",
  exit: "平仓",
  manual: "手动",
  other: "其他",
};

const LONG_COLOR = "#26a69a";
const SHORT_COLOR = "#ef5350";
const MANUAL_COLOR = "#3d8bfd";
const NEUTRAL_COLOR = "#8b9bb0";

type Decision = {
  id: number;
  symbol: string;
  signal_direction?: string;
  final_action: string;
  risk_reason?: string | null;
  ai_reasoning?: string | null;
  ts: number;
};

type View = {
  key: string;
  groupKey: string;
  symbol: string;
  kind: Kind;
  color: string;
  icon: ReactNode;
  title: string;
  facts: string[];
  reason?: string;
  tsMs: number;
  raw: unknown;
};

type Group = View & {
  count: number;
  oldestMs: number;
  decision?: Decision;
  decisionMs?: number;
};

/** Prices arrive as strings/numbers with float tails; keep the shortest faithful form. */
function priceText(value: unknown): string | null {
  if (value === null || value === undefined || value === "") return null;
  const n = Number(value);
  if (!Number.isFinite(n) || n <= 0) return null;
  const digits = n >= 1000 ? 2 : n >= 1 ? 4 : 6;
  return new Intl.NumberFormat("en-US", {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  }).format(n);
}

function clockText(d: Date): string {
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

function relativeText(tsMs: number, nowMs: number): string {
  if (!tsMs) return "";
  const sec = Math.max(0, Math.round((nowMs - tsMs) / 1000));
  if (sec < 10) return "刚刚";
  if (sec < 60) return `${sec} 秒前`;
  const min = Math.round(sec / 60);
  if (min < 60) return `${min} 分钟前`;
  const hour = Math.round(min / 60);
  if (hour < 24) return `${hour} 小时前`;
  return `${Math.round(hour / 24)} 天前`;
}

function describe(raw: any): View {
  const snap = raw?.snapshot && typeof raw.snapshot === "object" ? raw.snapshot : {};
  const indicators = snap.indicators && typeof snap.indicators === "object" ? snap.indicators : {};
  const reasonCode = typeof snap.reason === "string" ? snap.reason : undefined;
  const symbol = raw?.symbol || "—";
  const strategyId = raw?.strategy_id;
  const tsMs = Number(raw?.ts) > 0 ? Number(raw.ts) * 1000 : 0;
  const strategyFact = strategyId != null ? `策略 #${strategyId}` : "";

  const base = {
    key: String(raw?.event_id ?? `${symbol}:${tsMs}`),
    symbol,
    tsMs,
    raw,
    reason: reasonCode ? label(SIGNAL_REASON_LABEL, reasonCode) : undefined,
  };

  if (raw?.event_type === "SIGNAL") {
    const dir = String(snap.signal ?? "").toUpperCase();
    const isLong = dir === "LONG";
    const isShort = dir === "SHORT";
    const price = priceText(indicators.close ?? snap.close);
    return {
      ...base,
      groupKey: `SIGNAL:${symbol}:${strategyId ?? "-"}:${dir}:${reasonCode ?? "-"}`,
      kind: "signal",
      color: isLong ? LONG_COLOR : isShort ? SHORT_COLOR : NEUTRAL_COLOR,
      icon: isLong ? <ArrowUpOutlined /> : isShort ? <ArrowDownOutlined /> : <MinusOutlined />,
      title: `${symbol} 出现${isLong ? "做多" : isShort ? "做空" : "方向待定"}信号`,
      facts: [price ? `价格 ${price}` : "", strategyFact].filter(Boolean),
    };
  }

  if (raw?.event_type === "STOP") {
    const isTakeProfit = reasonCode === "TAKE_PROFIT" || raw?.source === "LOCAL_TP";
    const mark = priceText(snap.mark);
    const target = priceText(isTakeProfit ? (snap.take_profit ?? snap.stop_price) : snap.stop_price);
    return {
      ...base,
      groupKey: `STOP:${symbol}:${snap.position_id ?? "-"}:${reasonCode ?? "-"}`,
      kind: "exit",
      color: isTakeProfit ? LONG_COLOR : SHORT_COLOR,
      icon: isTakeProfit ? <ArrowUpOutlined /> : <ArrowDownOutlined />,
      title: `${symbol} 触发${isTakeProfit ? "止盈" : "止损"}，已自动平仓`,
      facts: [
        mark ? `标记价 ${mark}` : "",
        target ? `${isTakeProfit ? "止盈价" : "止损价"} ${target}` : "",
        snap.position_id != null ? `持仓 #${snap.position_id}` : "",
      ].filter(Boolean),
    };
  }

  if (raw?.event_type === "MANUAL_TEST") {
    return {
      ...base,
      groupKey: `MANUAL_TEST:${symbol}:${strategyId ?? "-"}`,
      kind: "manual",
      color: MANUAL_COLOR,
      icon: <ThunderboltOutlined />,
      title: `${symbol} 手动试跑了一次策略`,
      facts: [strategyFact, "不计入自动触发"].filter(Boolean),
    };
  }

  // Unknown event type: keep it visible rather than silently dropping it.
  return {
    ...base,
    groupKey: `${raw?.event_type ?? "?"}:${symbol}:${raw?.source ?? "-"}`,
    kind: "other",
    color: NEUTRAL_COLOR,
    icon: <MinusOutlined />,
    title: `${symbol} ${raw?.event_type ?? "未知事件"}`,
    facts: [strategyFact, raw?.source ? String(raw.source) : ""].filter(Boolean),
  };
}

/** Newest decision for the group's symbol inside its own time window. */
function matchDecision(group: Group, decisions: Decision[]): Decision | undefined {
  const from = group.oldestMs / 1000 - 2;
  const to = group.tsMs / 1000 + 2;
  return decisions.find((d) => d.symbol === group.symbol && d.ts >= from && d.ts <= to);
}

export default function EventStream({
  events,
  decisions,
  isGold,
}: {
  events: any[];
  decisions?: Decision[];
  isGold: boolean;
}) {
  const { token } = theme.useToken();
  const [kind, setKind] = useState<"all" | Kind>("all");
  const [openKey, setOpenKey] = useState<string | null>(null);
  // Clock for the "3 分钟前" labels. Snapshots arrive at least every 5 s, so re-reading the
  // clock when the feed changes keeps the labels honest without a timer of our own.
  const [nowMs, setNowMs] = useState(() => Date.now());

  const views = useMemo(() => (Array.isArray(events) ? events : []).map(describe), [events]);

  const groups = useMemo(() => {
    const byKey = new Map<string, Group>();
    for (const v of views) {
      const seen = byKey.get(v.groupKey);
      if (seen) {
        seen.count += 1;
        seen.oldestMs = Math.min(seen.oldestMs, v.tsMs);
      } else {
        byKey.set(v.groupKey, { ...v, count: 1, oldestMs: v.tsMs });
      }
    }
    const list = [...byKey.values()];
    // The audit trail fills in what became of each signal (matched once per merged group).
    for (const g of list) {
      if (g.kind === "exit" || !Array.isArray(decisions) || decisions.length === 0) continue;
      const d = matchDecision(g, decisions);
      if (d) {
        g.decision = d;
        g.decisionMs = d.ts * 1000;
      }
    }
    return list;
  }, [views, decisions]);

  useEffect(() => {
    setNowMs(Date.now());
  }, [groups]);

  const present = useMemo(() => new Set(groups.map((g) => g.kind)), [groups]);
  const activeKind = kind !== "all" && !present.has(kind) ? "all" : kind;
  const shown = activeKind === "all" ? groups : groups.filter((g) => g.kind === activeKind);

  const filterOptions = (["all", ...(Object.keys(KIND_LABEL) as Kind[]).filter((k) => present.has(k))] as const).map(
    (k) => ({ value: k, label: k === "all" ? "全部" : KIND_LABEL[k] }),
  );

  const toneColor: Record<"ok" | "warn" | "bad" | "muted", string> = {
    ok: "#16a34a",
    warn: "#d97706",
    bad: "#dc2626",
    muted: token.colorTextSecondary,
  };

  return (
    <Card
      title={
        <Space size={6}>
          交易事件流
          <Tooltip
            title={
              <div style={{ fontSize: 12, lineHeight: 1.6 }}>
                按时间倒序显示后端推送的实时事件：策略信号、本地止盈止损、手动试跑。
                <br />
                第一句是发生了什么，标签是价格 / 策略 / 持仓；相同的重复事件会合并成一行。
                <br />
                「结果」来自审计日志（AI 研判 + 风控），完整记录见「流水审计」页。
              </div>
            }
          >
            <QuestionCircleOutlined style={{ color: token.colorTextTertiary, cursor: "help" }} />
          </Tooltip>
        </Space>
      }
      extra={
        filterOptions.length > 2 ? (
          <Segmented
            size="small"
            value={activeKind}
            onChange={(v) => setKind(v as "all" | Kind)}
            options={filterOptions as { value: string; label: string }[]}
          />
        ) : undefined
      }
      styles={{ body: { maxHeight: 400, overflow: "auto", paddingTop: 16 } }}
    >
      {shown.length === 0 ? (
        <Empty
          image={Empty.PRESENTED_IMAGE_SIMPLE}
          description={
            <span style={{ fontSize: 12, color: token.colorTextSecondary }}>
              {isGold ? (
                "黄金通道尚未接入 MT5 行情，暂无事件"
              ) : (
                <>
                  暂无事件
                  <br />
                  策略产生信号、触发止盈止损、手动试跑时会实时出现在这里
                </>
              )}
            </span>
          }
          style={{ margin: "24px 0" }}
        />
      ) : (
        <>
          <Timeline
            items={shown.map((g) => {
              const at = g.tsMs ? new Date(g.tsMs) : null;
              const firstAt = g.count > 1 && g.oldestMs ? new Date(g.oldestMs) : null;
              const expanded = openKey === g.key;
              const outcome = g.decision
                ? {
                    text: label(FINAL_ACTION_LABEL, g.decision.final_action),
                    tone: FINAL_ACTION_TONE[g.decision.final_action] ?? "muted",
                  }
                : undefined;
              const outcomeDetail = g.decision
                ? (g.decision.risk_reason && label(RISK_REASON_LABEL, g.decision.risk_reason)) ||
                  g.decision.ai_reasoning ||
                  undefined
                : undefined;

              return {
                key: g.key,
                icon: (
                  <span
                    style={{
                      display: "inline-flex",
                      alignItems: "center",
                      justifyContent: "center",
                      width: 18,
                      height: 18,
                      borderRadius: "50%",
                      background: g.color,
                      color: "#fff",
                      fontSize: 10,
                    }}
                  >
                    {g.icon}
                  </span>
                ),
                content: (
                  <div style={{ marginTop: -2 }}>
                    <div style={{ fontSize: 13, fontWeight: 600, color: token.colorText }}>{g.title}</div>

                    <div
                      style={{
                        display: "flex",
                        flexWrap: "wrap",
                        alignItems: "center",
                        gap: 6,
                        marginTop: 2,
                      }}
                    >
                      <span
                        style={{
                          fontSize: 12,
                          fontVariantNumeric: "tabular-nums",
                          color: token.colorTextSecondary,
                        }}
                      >
                        {at ? clockText(at) : "—"}
                      </span>
                      {at && (
                        <span style={{ fontSize: 12, color: token.colorTextTertiary }}>
                          {relativeText(g.tsMs, nowMs)}
                        </span>
                      )}
                      {g.facts.map((f) => (
                        <Tag
                          key={f}
                          variant="filled"
                          style={{ marginInlineEnd: 0, fontSize: 11, lineHeight: "18px" }}
                        >
                          {f}
                        </Tag>
                      ))}
                      {g.count > 1 && (
                        <Tooltip title={firstAt ? `相同事件合并显示，最早一次在 ${clockText(firstAt)}` : undefined}>
                          <Tag variant="filled" color="blue" style={{ marginInlineEnd: 0, fontSize: 11, lineHeight: "18px" }}>
                            重复 {g.count} 次
                          </Tag>
                        </Tooltip>
                      )}
                    </div>

                    {g.reason && (
                      <div style={{ fontSize: 12, color: token.colorTextSecondary, marginTop: 2 }}>
                        原因：{g.reason}
                      </div>
                    )}

                    {g.decision && (
                      <div
                        style={{
                          display: "flex",
                          flexWrap: "wrap",
                          alignItems: "center",
                          gap: 6,
                          marginTop: 2,
                          fontSize: 12,
                          color: token.colorTextSecondary,
                        }}
                      >
                        结果：
                        <Tooltip title={outcomeDetail}>
                          <span
                            style={{
                              fontWeight: 600,
                              color: toneColor[outcome?.tone ?? "muted"],
                              cursor: outcomeDetail ? "help" : "default",
                            }}
                          >
                            {outcome?.text ?? g.decision.final_action}
                          </span>
                        </Tooltip>
                        {g.decisionMs ? (
                          <span style={{ color: token.colorTextTertiary }}>
                            决策 {clockText(new Date(g.decisionMs))}
                          </span>
                        ) : null}
                      </div>
                    )}

                    <a
                      style={{ fontSize: 12, color: token.colorTextTertiary }}
                      onClick={() => setOpenKey(expanded ? null : g.key)}
                    >
                      {expanded ? "收起原始数据" : "原始数据"}
                    </a>
                    {expanded && (
                      <pre
                        style={{
                          margin: "6px 0 0",
                          padding: 8,
                          maxHeight: 220,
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
                        {JSON.stringify({ event: g.raw, decision: g.decision ?? null }, null, 2)}
                      </pre>
                    )}
                  </div>
                ),
              };
            })}
          />
          <div style={{ fontSize: 11, color: token.colorTextTertiary, textAlign: "right" }}>
            最近 {shown.length} 条 · 新的在上
          </div>
        </>
      )}
    </Card>
  );
}
