import { useState, type ReactNode } from "react";
import { Card, Space, Tag, Tooltip, Typography, theme } from "antd";
import { QuestionCircleOutlined } from "@ant-design/icons";
import {
  DATA_TRUST_LABEL,
  NEWS_PHASE_LABEL,
  NEWS_WINDOW_STATE_LABEL,
  POSITION_ACTION_LABEL,
  label,
} from "../utils/labels";

/**
 * 消息情报的「风控姿态」。
 *
 * 之前这里直接 `JSON.stringify(bus.news_intel.constraints)`，看到的是
 * `{"block_new_entries":false,"cancel_open_orders":false,...}`——既不知道哪个字段在拦截，
 * 也不知道该不该紧张。现在改成三块：
 *
 *  1. 一句话结论（未限制 / 限制生效中 / 仅告警 / 恢复锁定）；
 *  2. 每条实际生效的约束一行中文，值带颜色，未启用的保持灰色；
 *  3. 窗口列表（生效中优先，待触发的排在后面，剩余时间用「天/小时」）。
 *
 * 原始 JSON 折叠保留在底部——排查时仍然需要它，但不该是默认视图。
 * 语义严格对齐 `app/core/news_intel/risk_bridge.py`：enforce_risk=false 时所有防守动作停用，
 * lease 过期时沿用最后一份快照（不会悄悄放行）。
 */

type Props = {
  state: any;
  /** `/api/news/windows/active` 的 `windows` 数组。 */
  windows: any[];
  /** 人工解除指定窗口（调用方负责弹窗与刷新）。 */
  onRelease?: (w: any) => void;
};

function fmtSeconds(sec: unknown): string {
  const n = Number(sec);
  if (!Number.isFinite(n) || n <= 0) return "已到期";
  if (n < 60) return `${Math.round(n)} 秒`;
  if (n < 3600) return `${Math.round(n / 60)} 分钟`;
  if (n < 86400) {
    const h = Math.floor(n / 3600);
    const m = Math.round((n % 3600) / 60);
    return m ? `${h} 小时 ${m} 分` : `${h} 小时`;
  }
  const d = Math.floor(n / 86400);
  const h = Math.round((n % 86400) / 3600);
  return h ? `${d} 天 ${h} 小时` : `${d} 天`;
}

/** 一行「名称 — 值」。放在模块作用域：渲染期新建组件会被 react-hooks 规则拦下。 */
function Row({ name, children, hint }: { name: string; children: ReactNode; hint?: string }) {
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
      <span style={{ color: token.colorText, textAlign: "right" }}>{children}</span>
    </div>
  );
}

export default function NewsRiskPosture({ state, windows, onRelease }: Props) {
  const { token } = theme.useToken();
  const [rawOpen, setRawOpen] = useState(false);

  const constraints = state?.constraints || {};
  const meta = state?.constraints_meta || {};
  const enabled = state?.enabled !== false;
  const enforce = meta.enforce_risk !== false;
  const failClosed = Boolean(meta.fail_closed);
  const leaseExpired = Boolean(state?.lease_expired);
  const recoveryLock = Boolean(state?.recovery_fail_closed);
  const symbols: string[] = Array.isArray(state?.symbols) ? state.symbols : [];
  const phase = String(state?.phase ?? "");

  const positionAction = String(constraints.position_action ?? "none");
  const leverageCap = constraints.max_leverage;
  const notionalCap = constraints.max_notional_multiple;
  const blocking =
    Boolean(constraints.block_new_entries) ||
    Boolean(constraints.cancel_open_orders) ||
    Boolean(constraints.slippage_guard) ||
    leverageCap != null ||
    (positionAction !== "none" && positionAction !== "");

  const cardTitle = (
    <Space size={6}>
      风控姿态
      <Tooltip
        title={
          <div style={{ fontSize: 12, lineHeight: 1.6 }}>
            这里是新闻风控此刻对交易的实际限制，来自内存中的合并约束。
            <br />
            只有「是」的项会拦单；灰色项表示未启用。
            <br />
            拦截/撤单/减仓的历史记录见「流水审计」页。
          </div>
        }
      >
        <QuestionCircleOutlined style={{ color: token.colorTextTertiary, cursor: "help" }} />
      </Tooltip>
    </Space>
  );

  // 首次加载时 state 还是 null：不要用默认值假装「未限制交易」。
  if (!state) {
    return (
      <Card title={cardTitle} style={{ marginBottom: 16 }}>
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
          正在读取风控状态…
        </Typography.Text>
      </Card>
    );
  }

  // 结论：顺序即优先级 —— 关闭 > 恢复锁定 > 仅告警 > 限制生效 > 未限制
  let banner: { text: string; color: string; hint: string };
  if (!enabled) {
    banner = {
      text: "消息情报未启用",
      color: "default",
      hint: "整个模块关闭，新闻数据不参与任何风控判断。",
    };
  } else if (recoveryLock) {
    banner = {
      text: "恢复失败锁定：禁止开新仓",
      color: "red",
      hint: "启动/恢复过程出错，按 fail-closed 处理；重启 NewsIntel 运行时可解除。",
    };
  } else if (!enforce) {
    banner = {
      text: "仅告警：防守动作已关闭",
      color: "orange",
      hint: "enforce_risk=false —— 窗口照常展示，但不会拦单、撤单或调整持仓。",
    };
  } else if (blocking) {
    banner = {
      text: leaseExpired ? "限制生效中（租约已过期，沿用最后快照）" : "限制生效中",
      color: "red",
      hint: leaseExpired
        ? "内存租约过期，风控仍在拦截；重启或等运行时心跳恢复即可刷新。"
        : "以下约束正在对开仓/持仓生效。",
    };
  } else {
    banner = {
      text: "未限制交易",
      color: "green",
      hint: failClosed
        ? "当前无限制；但新闻数据不可用时会自动禁止开仓（fail_closed=true）。"
        : "当前无限制；新闻数据不可用时默认放行（不会自动禁开）。",
    };
  }

  const yesNo = (v: unknown, onColor: string): ReactNode =>
    v ? <span style={{ color: onColor, fontWeight: 600 }}>是</span> : <span style={{ color: token.colorTextTertiary }}>否</span>;

  const dim = (t: ReactNode) => <span style={{ color: token.colorTextTertiary }}>{t}</span>;

  const activeWindows = (windows || []).filter((w) => w.state === "IN_WINDOW" || w.state === "COOLDOWN");
  const upcoming = (windows || []).filter((w) => w.state === "SCHEDULED");
  const ordered = [...activeWindows, ...upcoming];

  return (
    <Card
      title={cardTitle}
      extra={
        <Tag color={banner.color} style={{ marginInlineEnd: 0 }} title={banner.hint}>
          {label(NEWS_PHASE_LABEL, phase || "IDLE")}
        </Tag>
      }
      style={{ marginBottom: 16 }}
      styles={{ body: { paddingTop: 12 } }}
    >
      <div
        style={{
          display: "flex",
          alignItems: "center",
          gap: 8,
          padding: "8px 10px",
          marginBottom: 10,
          borderRadius: 6,
          background: token.colorFillQuaternary,
          fontSize: 13,
          fontWeight: 600,
          color:
            banner.color === "red"
              ? "#dc2626"
              : banner.color === "orange"
                ? "#d97706"
                : banner.color === "green"
                  ? "#16a34a"
                  : token.colorTextSecondary,
        }}
      >
        {banner.text}
      </div>

      <div>
        <Row name="禁止开新仓">{yesNo(constraints.block_new_entries, "#dc2626")}</Row>
        <Row name="撤销挂单">{yesNo(constraints.cancel_open_orders, "#d97706")}</Row>
        <Row name="滑点保护（市价单）">{yesNo(constraints.slippage_guard, "#d97706")}</Row>
        <Row name="持仓动作">
          {positionAction && positionAction !== "none" ? (
            <span style={{ color: "#d97706", fontWeight: 600 }}>{label(POSITION_ACTION_LABEL, positionAction)}</span>
          ) : (
            dim(label(POSITION_ACTION_LABEL, "none"))
          )}
        </Row>
        <Row name="杠杆上限" hint="window 规则可下发更低的杠杆上限">
          {leverageCap != null ? <span style={{ fontWeight: 600 }}>≤ {String(leverageCap)}×</span> : dim("不限")}
        </Row>
        {notionalCap != null && (
          <Row name="名义仓位上限" hint="按账户权益的倍数">
            <span style={{ fontWeight: 600 }}>≤ {String(notionalCap)}× 权益</span>
          </Row>
        )}
        <Row name="生效范围" hint="空表示全部品种">
          {symbols.length ? (
            <span>
              {symbols.map((s) => (
                <Tag key={s} bordered={false} style={{ marginInlineEnd: 4, fontSize: 11 }}>
                  {s}
                </Tag>
              ))}
            </span>
          ) : (
            dim("全部品种")
          )}
        </Row>
        <Row name="数据可信度">
          <span
            style={{
              color:
                state?.data_trust === "OK" ? token.colorTextSecondary : state?.data_trust === "STALE" ? "#d97706" : "#dc2626",
            }}
          >
            {label(DATA_TRUST_LABEL, state?.data_trust ?? "-")}
          </span>
        </Row>
        <Row
          name="故障处理"
          hint="新闻数据不可用（UNAVAILABLE）且无窗口时的策略"
        >
          {failClosed ? (
            <span style={{ color: "#dc2626", fontWeight: 600 }}>禁止开仓</span>
          ) : (
            <span style={{ color: token.colorTextSecondary }}>放行（不拦截）</span>
          )}
        </Row>
        <Row name="内部租约">
          {leaseExpired ? (
            <span style={{ color: "#dc2626", fontWeight: 600 }}>已过期</span>
          ) : (
            <span style={{ color: token.colorTextSecondary }}>正常</span>
          )}
        </Row>
      </div>

      <div style={{ marginTop: 12 }}>
        <div style={{ fontSize: 12, color: token.colorTextTertiary, marginBottom: 6 }}>
          窗口（{activeWindows.length ? `${activeWindows.length} 个生效中` : "无生效"} · {upcoming.length} 个待触发）
        </div>
        {ordered.length === 0 ? (
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            当前没有进行中或待触发的新闻窗口
          </Typography.Text>
        ) : (
          ordered.map((w) => {
            const isActive = w.state === "IN_WINDOW" || w.state === "COOLDOWN";
            return (
              <div
                key={w.window_id}
                style={{
                  border: `1px solid ${token.colorBorderSecondary}`,
                  borderRadius: 6,
                  padding: "8px 10px",
                  marginBottom: 8,
                  background: isActive ? token.colorFillQuaternary : undefined,
                }}
              >
                <div style={{ display: "flex", alignItems: "center", gap: 6, flexWrap: "wrap" }}>
                  <Tag color={isActive ? (w.severity === "A" ? "red" : "orange") : "default"} title={w.state}>
                    {label(NEWS_WINDOW_STATE_LABEL, w.state)}
                  </Tag>
                  <span style={{ fontSize: 12, fontWeight: 600 }}>{w.title || w.window_id}</span>
                  {onRelease && (
                    <a
                      style={{ marginLeft: "auto", fontSize: 11, color: token.colorTextTertiary }}
                      onClick={() => onRelease(w)}
                    >
                      人工解除
                    </a>
                  )}
                </div>
                <div style={{ fontSize: 11, color: token.colorTextSecondary, marginTop: 4 }}>
                  {isActive ? "剩余 " : "距开始 "}
                  {fmtSeconds(w.remaining_sec)}
                  {w.severity ? ` · ${w.severity} 级` : ""}
                  {w.merged_from?.length ? ` · 合并自 ${w.merged_from.length} 条` : ""}
                  {w.extensions ? ` · 延长 ×${w.extensions}` : ""}
                </div>
              </div>
            );
          })
        )}
      </div>

      <a
        style={{ fontSize: 12, color: token.colorTextTertiary }}
        onClick={() => setRawOpen((v) => !v)}
      >
        {rawOpen ? "收起原始数据" : "原始数据"}
      </a>
      {rawOpen && (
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
          {JSON.stringify({ constraints, constraints_meta: meta, data_trust: state?.data_trust, symbols }, null, 2)}
        </pre>
      )}
    </Card>
  );
}
