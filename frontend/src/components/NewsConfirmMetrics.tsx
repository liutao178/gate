import { useState, type ReactNode } from "react";
import { Card, Space, Tag, Tooltip, Typography, theme } from "antd";
import { ExportOutlined, QuestionCircleOutlined } from "@ant-design/icons";
import { formatDateTimeUtc } from "../utils/datetime";
import {
  CONFIRM_FIELD_LABEL,
  CONFIRM_METRIC_LABEL,
  CONFIRM_SOURCE_LABEL,
  CONFIRM_UNIT_LABEL,
  label,
} from "../utils/labels";

/**
 * 消息情报的「确认数据」。
 *
 * 这条数据是**二次确认**用的参考值（ETF 流向、FedWatch 可达性），给人工判断提供依据，
 * 不参与日内硬风控。之前直接打印 `JSON.stringify(value)`：指标名是 `btc_spot_etf_net_flow`，
 * 值是 `{"net_flow":null,"unit":"unknown_scrape",...}`——看不出哪个数能用、这个数代表什么。
 *
 * 现在每条指标一张小卡：中文指标名 + 数据性质标签（盘后 T+1 / 接口探测），
 * 已知字段逐行翻译，`note` 原样作为「说明」（后端原文，不做二次解读），
 * 来源给可点链接；未知字段仍然走折叠的原始 JSON，不丢信息。
 */

/** 数值型字段的展示顺序；其余字段按出现顺序跟在后面。 */
const FIELD_ORDER = ["net_flow", "cut_prob", "hike_prob", "hold_prob", "reachable"];
/** 这两个字段单独渲染（说明/来源链接），不在键值行里重复。 */
const SPECIAL_FIELDS = new Set(["note", "source_url"]);

type Metric = {
  metric_key: string;
  value?: Record<string, any> | null;
  as_of?: string | null;
  is_eod?: boolean;
  source?: string | null;
};

function fmtValue(v: unknown): ReactNode {
  if (v === null || v === undefined) return "—";
  if (typeof v === "boolean") return v ? "是" : "否";
  if (typeof v === "number") {
    return Number.isInteger(v) ? String(v) : v.toFixed(2);
  }
  if (typeof v === "string") return v || "—";
  return JSON.stringify(v);
}

export default function NewsConfirmMetrics({ items }: { items: Metric[] }) {
  const { token } = theme.useToken();
  const [rawKey, setRawKey] = useState<string | null>(null);

  const list = Array.isArray(items) ? items : [];

  return (
    <Card
      title={
        <Space size={6}>
          确认数据
          <Tooltip
            title={
              <div style={{ fontSize: 12, lineHeight: 1.6 }}>
                用于人工二次确认的参考指标，来自外部数据源（ETF 流向、CME FedWatch 等）。
                <br />
                它们不参与日内硬风控——新闻风控只看日历与快讯。
                <br />
                「盘后 T+1」表示当日收盘后才更新，盘中不能用它判断。
              </div>
            }
          >
            <QuestionCircleOutlined style={{ color: token.colorTextTertiary, cursor: "help" }} />
          </Tooltip>
        </Space>
      }
      style={{ marginBottom: 16 }}
      styles={{ body: { paddingTop: 12 } }}
    >
      {list.length === 0 ? (
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
          暂无确认数据（数据源可能不可达）
        </Typography.Text>
      ) : (
        list.map((m) => {
          const value = m.value || {};
          const keys = Object.keys(value).filter((k) => !SPECIAL_FIELDS.has(k));
          const ordered = [
            ...FIELD_ORDER.filter((k) => keys.includes(k)),
            ...keys.filter((k) => !FIELD_ORDER.includes(k)),
          ];
          const note = typeof value.note === "string" ? value.note : null;
          const url = typeof value.source_url === "string" ? value.source_url : null;
          const open = rawKey === m.metric_key;

          return (
            <div
              key={m.metric_key}
              style={{
                border: `1px solid ${token.colorBorderSecondary}`,
                borderRadius: 6,
                padding: "8px 10px",
                marginBottom: 8,
              }}
            >
              <div style={{ display: "flex", alignItems: "center", gap: 6, flexWrap: "wrap" }}>
                <span style={{ fontSize: 12, fontWeight: 600 }} title={m.metric_key}>
                  {label(CONFIRM_METRIC_LABEL, m.metric_key)}
                </span>
                {m.is_eod && <Tag style={{ marginInlineEnd: 0, fontSize: 11 }}>盘后 T+1</Tag>}
                {m.source && (
                  <Tag bordered={false} style={{ marginInlineEnd: 0, fontSize: 11 }}>
                    {label(CONFIRM_SOURCE_LABEL, m.source)}
                  </Tag>
                )}
                <span style={{ marginLeft: "auto", fontSize: 11, color: token.colorTextTertiary }}>
                  {m.as_of ? `${formatDateTimeUtc(m.as_of)} UTC` : "时间未知"}
                </span>
              </div>

              <div style={{ marginTop: 6 }}>
                {ordered.map((k) => (
                  <div
                    key={k}
                    style={{
                      display: "flex",
                      justifyContent: "space-between",
                      gap: 12,
                      fontSize: 12,
                      padding: "2px 0",
                    }}
                  >
                    <span style={{ color: token.colorTextSecondary, whiteSpace: "nowrap" }}>
                      {label(CONFIRM_FIELD_LABEL, k)}
                    </span>
                    <span
                      style={{
                        color:
                          value[k] === null || value[k] === undefined
                            ? token.colorTextTertiary
                            : token.colorText,
                        textAlign: "right",
                      }}
                    >
                      {k === "unit" && typeof value[k] === "string"
                        ? label(CONFIRM_UNIT_LABEL, value[k])
                        : fmtValue(value[k])}
                      {k === "reachable" && value[k] === false ? "（源不可达）" : ""}
                    </span>
                  </div>
                ))}
                {ordered.length === 0 && (
                  <div style={{ fontSize: 12, color: token.colorTextTertiary }}>该指标暂无可用字段</div>
                )}
              </div>

              {note && (
                <div style={{ fontSize: 11, color: token.colorTextSecondary, marginTop: 4 }}>
                  说明：{note}
                </div>
              )}
              {url && (
                <div style={{ fontSize: 11, marginTop: 2 }}>
                  <a href={url} target="_blank" rel="noreferrer" style={{ color: token.colorTextTertiary }}>
                    来源 <ExportOutlined style={{ fontSize: 10 }} />
                  </a>
                </div>
              )}

              <a
                style={{ fontSize: 11, color: token.colorTextTertiary }}
                onClick={() => setRawKey(open ? null : m.metric_key)}
              >
                {open ? "收起原始数据" : "原始数据"}
              </a>
              {open && (
                <pre
                  style={{
                    margin: "6px 0 0",
                    padding: 8,
                    maxHeight: 200,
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
                  {JSON.stringify(m, null, 2)}
                </pre>
              )}
            </div>
          );
        })
      )}
    </Card>
  );
}
