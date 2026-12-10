import { useEffect, useState } from "react";
import { Card, Space, Tag, Tooltip, Typography, theme } from "antd";
import { QuestionCircleOutlined } from "@ant-design/icons";
import {
  DATA_TRUST_LABEL,
  NEWS_SOURCE_LABEL,
  NEWS_SOURCE_STATE_LABEL,
  label,
} from "../utils/labels";

/**
 * 消息情报的「数据源健康」。
 *
 * 原来只画了 `<Tag>{state}</Tag> {source}` —— 看到 `UNAVAILABLE fedwatch` 既不知道这是什么源，
 * 也不知道坏了多久、为什么坏、有没有影响风控。
 *
 * 现在每个源一行：中文名 + 状态 + 最近一次成功（相对时间）+ 连续失败次数 + 失败详情（折叠提示）。
 * 有问题的源排前面，所以「谁在坏」一眼可见，全绿时又只占三行。
 *
 * 两个容易误解的点写进了提示文案里：
 *  - 单个源的 OK/STALE/UNAVAILABLE 与顶部的 `data_trust` 不是一回事，
 *    `data_trust` 只看日历数据的新鲜度（决定要不要 fail-closed）；
 *  - STALE 是「连续失败 1–2 次」，到第 3 次才升级成 UNAVAILABLE。
 */

const STATE_TONE: Record<string, { color: string; rank: number }> = {
  UNAVAILABLE: { color: "red", rank: 0 },
  STALE: { color: "orange", rank: 1 },
  OK: { color: "green", rank: 2 },
};

function parseUtc(value: unknown): Date | null {
  if (value == null || value === "") return null;
  let s = String(value).trim();
  if (!/[zZ]|[+-]\d{2}:?\d{2}$/.test(s)) s += "Z"; // API 返回 naive UTC
  const d = new Date(s.replace(" ", "T"));
  return Number.isNaN(d.getTime()) ? null : d;
}

function agoText(then: Date | null, nowMs: number): string {
  if (!then) return "从未成功";
  const sec = Math.max(0, Math.round((nowMs - then.getTime()) / 1000));
  if (sec < 60) return "刚刚";
  const min = Math.round(sec / 60);
  if (min < 60) return `${min} 分钟前`;
  const hour = Math.round(min / 60);
  if (hour < 24) return `${hour} 小时前`;
  return `${Math.round(hour / 24)} 天前`;
}

type Source = {
  source: string;
  state?: string;
  last_ok_at?: string | null;
  consecutive_failures?: number;
  detail?: string | null;
};

export default function NewsSourceHealth({ trust }: { trust: any }) {
  const { token } = theme.useToken();
  // 相对时间需要「现在」，但渲染期不能读时钟（react-hooks/purity）；跟着数据刷新即可。
  const [nowMs, setNowMs] = useState(() => Date.now());

  const sources: Source[] = Array.isArray(trust?.sources) ? trust.sources : [];
  const trustState = String(trust?.data_trust ?? "");

  useEffect(() => {
    setNowMs(Date.now());
  }, [trust]);

  const sorted = [...sources].sort((a, b) => {
    const ra = STATE_TONE[a.state ?? ""]?.rank ?? 1;
    const rb = STATE_TONE[b.state ?? ""]?.rank ?? 1;
    return ra - rb;
  });
  const healthy = sources.filter((s) => s.state === "OK").length;

  return (
    <Card
      title={
        <Space size={6}>
          数据源健康
          <Tooltip
            title={
              <div style={{ fontSize: 12, lineHeight: 1.6 }}>
                每个外部数据源最近一次的抓取结果。
                <br />
                连续失败 1–2 次记为「偶发失败」，第 3 次起记为「不可用」。
                <br />
                顶部「数据可信度」是另一回事：它只看日历数据有多新，用来决定是否触发
                fail-closed（数据不可用时是否禁止开仓）。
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
      {!trust ? (
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
          正在读取数据源状态…
        </Typography.Text>
      ) : sources.length === 0 ? (
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
          暂无数据源记录（新闻情报运行后会自动出现）
        </Typography.Text>
      ) : (
        <>
          <div
            style={{
              display: "flex",
              alignItems: "center",
              gap: 8,
              marginBottom: 8,
              fontSize: 12,
            }}
          >
            <span style={{ color: token.colorTextSecondary }}>数据可信度</span>
            <Tag
              color={trustState === "OK" ? "green" : trustState === "STALE" ? "orange" : "red"}
              style={{ marginInlineEnd: 0 }}
            >
              {label(DATA_TRUST_LABEL, trustState || "-")}
            </Tag>
            <span style={{ marginLeft: "auto", color: token.colorTextTertiary }}>
              {healthy} / {sources.length} 正常
            </span>
          </div>

          {sorted.map((s) => {
            const tone = STATE_TONE[s.state ?? ""] ?? { color: "default", rank: 2 };
            const failures = Number(s.consecutive_failures || 0);
            const lastOk = parseUtc(s.last_ok_at);
            const detail = (s.detail || "").trim();
            return (
              <div key={s.source} style={{ padding: "5px 0", borderTop: `1px solid ${token.colorBorderSecondary}` }}>
                <div style={{ display: "flex", alignItems: "center", gap: 6, flexWrap: "wrap" }}>
                  <Tag color={tone.color} style={{ marginInlineEnd: 0 }} title={s.state}>
                    {label(NEWS_SOURCE_STATE_LABEL, s.state ?? "-")}
                  </Tag>
                  <span style={{ fontSize: 12, fontWeight: 600 }} title={s.source}>
                    {label(NEWS_SOURCE_LABEL, s.source)}
                  </span>
                  <span style={{ marginLeft: "auto", fontSize: 11, color: token.colorTextTertiary }}>
                    {lastOk ? `${s.state === "OK" ? "成功于" : "最近成功"} ${agoText(lastOk, nowMs)}` : "从未成功"}
                    {failures > 0 ? ` · 连续失败 ${failures} 次` : ""}
                  </span>
                </div>
                {detail && (
                  <Tooltip title={detail.length > 48 ? detail : undefined}>
                    <div
                      style={{
                        fontSize: 11,
                        color: token.colorTextSecondary,
                        marginTop: 2,
                        overflow: "hidden",
                        textOverflow: "ellipsis",
                        whiteSpace: "nowrap",
                        cursor: detail.length > 48 ? "help" : "default",
                      }}
                    >
                      {detail}
                    </div>
                  </Tooltip>
                )}
              </div>
            );
          })}
        </>
      )}
    </Card>
  );
}
