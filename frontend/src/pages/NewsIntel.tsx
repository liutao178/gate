import { useEffect, useState } from "react";
import {
  Button,
  Card,
  Col,
  Drawer,
  Form,
  Input,
  InputNumber,
  Modal,
  Row,
  Select,
  Space,
  Switch,
  Table,
  Tag,
  Typography,
  Upload,
  message,
} from "antd";
import {
  getNewsCalendar,
  getNewsConfirm,
  getNewsFeed,
  getNewsSettings,
  getNewsState,
  getNewsTrust,
  getNewsWindows,
  getWeekSummary,
  putNewsSettings,
  releaseNewsWindow,
  seedNewsTemplates,
  createNewsEvent,
  ingestNews,
  rotateWebhookSecret,
  rotateManualToken,
  getNewsReviewQueue,
  decideNewsReview,
} from "../api/client";
import { formatDateTime, formatDateTimeUtc } from "../utils/datetime";
import { NEWS_SCOPE_LABEL, NEWS_SEVERITY_LABEL, label } from "../utils/labels";

const CATEGORY_LABELS: Record<string, string> = {
  FED: "美联储",
  MACRO_DATA: "宏观数据",
  GEO_ENERGY: "地缘能源",
  GOLD_FLOW: "黄金流向",
  CRYPTO_NATIVE: "加密原生",
  TECH_SWAN: "技术黑天鹅",
};

function categoryLabel(v?: string) {
  if (!v) return "-";
  return CATEGORY_LABELS[v] || v;
}

export default function NewsIntelPage() {
  const [state, setState] = useState<any>(null);
  const [calendar, setCalendar] = useState<any[]>([]);
  const [windows, setWindows] = useState<any>(null);
  const [confirm, setConfirm] = useState<any[]>([]);
  const [feed, setFeed] = useState<any[]>([]);
  const [trust, setTrust] = useState<any>(null);
  const [summary, setSummary] = useState<any>(null);
  const [settings, setSettings] = useState<any>(null);
  const [review, setReview] = useState<any[]>([]);
  const [eventOpen, setEventOpen] = useState(false);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [form] = Form.useForm();

  const load = async () => {
    const [st, cal, win, conf, fd, tr, sum, cfg, rq] = await Promise.all([
      getNewsState(),
      getNewsCalendar(),
      getNewsWindows(),
      getNewsConfirm(),
      getNewsFeed(),
      getNewsTrust(),
      getWeekSummary(),
      getNewsSettings(),
      getNewsReviewQueue().catch(() => []),
    ]);
    setState(st);
    setCalendar(cal || []);
    setWindows(win);
    setConfirm(conf || []);
    setFeed(fd || []);
    setTrust(tr);
    setSummary(sum);
    setSettings(cfg);
    setReview(rq || []);
  };

  // v1.0.8: dangerous settings need explicit confirmation before PUT
  const saveSettings = async (vals: any) => {
    const prev = settings || {};
    if (vals.enforce_risk === false && prev.enforce_risk !== false) {
      const typed = window.prompt('关闭强制风控=只告警、全部防守动作停用。输入 "CONFIRM NO-GUARD" 确认：');
      if (typed !== "CONFIRM NO-GUARD") {
        message.warning("已取消：未保存 enforce_risk");
        return;
      }
    }
    if (
      vals.position_action === "reduce" &&
      (prev.position_action !== "reduce" || Number(vals.reduce_ratio) !== Number(prev.reduce_ratio))
    ) {
      const ok = window.confirm(
        `将启用「进窗按比例减仓」(reduce_ratio=${vals.reduce_ratio})。减仓为 reduceOnly 市价，确认？`,
      );
      if (!ok) {
        message.warning("已取消：未保存 reduce");
        return;
      }
    } else if (Number(vals.reduce_ratio) !== Number(prev.reduce_ratio)) {
      const ok = window.confirm(`确认将 reduce_ratio 改为 ${vals.reduce_ratio}？`);
      if (!ok) return;
    }
    await putNewsSettings(vals);
    message.success("已保存");
    load();
  };

  useEffect(() => {
    // News data (calendar / windows / trust) changes on a minute scale, not a 5 s one, and
    // this page fires nine requests per tick. Poll slowly and skip ticks while the tab is
    // hidden — the state is re-read the moment the user comes back.
    const tick = () => {
      if (document.hidden) return;
      load().catch(console.error);
    };
    tick();
    const t = setInterval(tick, 15000);
    document.addEventListener("visibilitychange", tick);
    return () => {
      clearInterval(t);
      document.removeEventListener("visibilitychange", tick);
    };
  }, []);

  const phaseColor =
    state?.phase === "IN_WINDOW"
      ? "red"
      : state?.phase === "COOLDOWN"
        ? "orange"
        : state?.data_trust === "UNAVAILABLE"
          ? "error"
          : state?.data_trust === "STALE"
            ? "orange"
            : "green";

  return (
    <div className="page-wrap">
      <Space style={{ marginBottom: 16 }} wrap>
        <Tag color={phaseColor}>
          Phase: {state?.phase || "-"}
          {state?.constraints_meta?.enforce_risk === false ? " · ALERT ONLY" : ""}
        </Tag>
        {state?.clock_tier && state.clock_tier !== "NORMAL" ? (
          <Tag color={state.clock_tier === "CRITICAL" ? "red" : "orange"}>Clock: {state.clock_tier}</Tag>
        ) : null}
        <Tag>Trust: {state?.data_trust || "-"}</Tag>
        <Tag>Lease: {state?.lease_expired ? "EXPIRED" : "OK"}</Tag>
        <Tag>Window: {state?.window_id || "-"}</Tag>
        <Button
          onClick={async () => {
            await seedNewsTemplates();
            message.success("已刷新内置模板");
            load();
          }}
        >
          刷新模板
        </Button>
        <Button type="primary" onClick={() => setSettingsOpen(true)}>消息情报设置</Button>
        <Button type="primary" onClick={() => setEventOpen(true)}>
          手动创建事件
        </Button>
        <Upload
          accept=".csv,text/csv"
          showUploadList={false}
          customRequest={async ({ file, onSuccess, onError }) => {
            try {
              const fd = new FormData();
              fd.append("file", file as File);
              const res = await fetch("/api/news/calendar/import", { method: "POST", body: fd });
              const json = await res.json();
              if (!json.ok && json.ok !== undefined && json.ok === false) throw new Error(json.message);
              message.success(`导入完成: +${json.data?.created || 0} / ~${json.data?.updated || 0}`);
              onSuccess?.(json);
              load();
            } catch (e) {
              message.error(String(e));
              onError?.(e as Error);
            }
          }}
        >
          <Button>导入 CSV</Button>
        </Upload>
      </Space>

      <Row gutter={16}>
        <Col span={16}>
          <Card title="本周 / 近14天日历" style={{ marginBottom: 16 }}>
            <Typography.Paragraph type="secondary">
              下周 A/B 级：{summary?.count ?? 0} 条
              {summary?.items?.slice(0, 3).map((x: any) => ` · ${x.title}`)}
            </Typography.Paragraph>
            <Table
              size="small"
              rowKey="id"
              dataSource={calendar}
              pagination={{ pageSize: 8 }}
              columns={[
                { title: "时间(UTC)", dataIndex: "scheduled_at", width: 170, render: formatDateTimeUtc },
                {
                  title: "等级",
                  dataIndex: "severity",
                  width: 70,
                  render: (v) => (
                    <Tag color={v === "A" ? "red" : v === "B" ? "orange" : "default"} title={v}>
                      {label(NEWS_SEVERITY_LABEL, v)}
                    </Tag>
                  ),
                },
                { title: "标题", dataIndex: "title" },
                {
                  title: "分类",
                  dataIndex: "category",
                  width: 120,
                  render: (v) => categoryLabel(v),
                },
                {
                  title: "影响范围",
                  dataIndex: "scope",
                  width: 100,
                  render: (v: string) => <span title={v}>{label(NEWS_SCOPE_LABEL, v)}</span>,
                },
                {
                  title: "备注",
                  width: 100,
                  render: (_, r) => (r.reference_only ? <Tag>参考</Tag> : null),
                },
              ]}
            />
          </Card>

          <Card 
            title="快讯" 
            style={{ marginBottom: 16 }}
            extra={(
              <Button
                type="primary"
                onClick={async () => {
                  const title = prompt("粘贴快讯标题");
                  if (!title) return;
                  const res = await ingestNews({ title });
                  message.success(
                    res?.cooldown_window_id
                      ? `已入库 · COOLDOWN ${res.severity} (${res.cooldown_window_id})`
                      : `已入库 · ${res?.severity || "?"}`,
                  );
                  load();
                }}
              >
                粘贴标题入库
              </Button>
            )}
          >
            <Table
              size="small"
              rowKey="id"
              dataSource={feed}
              pagination={{ pageSize: 5 }}
              columns={[
                { title: "时间", dataIndex: "created_at", width: 170, render: formatDateTime },
                {
                  width: 70,
                  title: "等级",
                  dataIndex: "severity",
                  render: (v) => (
                    <Tag color={v === "A" ? "red" : "default"} title={v}>
                      {label(NEWS_SEVERITY_LABEL, v)}
                    </Tag>
                  ),
                },
                { 
                  title: "标题",
                  dataIndex: "title",
                  ellipsis: true,
                  // width: 300,
                  // render: (v) => <Typography.Text style={{maxWidth: 300}} ellipsis={{tooltip: true}}>{v}</Typography.Text> 
                },
                {
                  width: 120,
                  title: "分类",
                  dataIndex: "category",
                  render: (v) => categoryLabel(v),
                },
              ]}
            />
          </Card>
          <Card title={`复核队列 (${review.length})`} style={{ marginBottom: 16 }}>
            <Typography.Paragraph type="secondary">
              低置信度或同关键词 24h 多次触发的快讯会进入此队列，不会自动开 COOLDOWN。
            </Typography.Paragraph>
            <Table
              size="small"
              rowKey="id"
              dataSource={review}
              pagination={{ pageSize: 5 }}
              locale={{ emptyText: "无待复核" }}
              columns={[
                { title: "时间", dataIndex: "created_at", width: 170, render: formatDateTime },
                {
                  title: "等级",
                  dataIndex: "severity",
                  width: 70,
                  render: (v) => (
                    <Tag color={v === "A" ? "red" : "orange"} title={v}>
                      {label(NEWS_SEVERITY_LABEL, v)}
                    </Tag>
                  ),
                },
                { title: "标题", dataIndex: "title", ellipsis: true },
                { title: "置信", dataIndex: "confidence", width: 80 },
                {
                  title: "操作",
                  width: 170,
                  render: (_, r) => (
                    <Space>
                      <Button
                        size="small"
                        onClick={async () => {
                          await decideNewsReview(r.id, "valid");
                          message.success("已标记有效");
                          load();
                        }}
                      >
                        有效
                      </Button>
                      <Button
                        size="small"
                        danger
                        onClick={async () => {
                          await decideNewsReview(r.id, "false_positive");
                          message.success("已标记误报");
                          load();
                        }}
                      >
                        误报
                      </Button>
                    </Space>
                  ),
                },
              ]}
            />
          </Card>
        </Col>

        <Col span={8}>
          <Card title="风控姿态" style={{ marginBottom: 16 }}>
            <pre style={{ whiteSpace: "pre-wrap", fontSize: 12 }}>
              {JSON.stringify(state?.constraints || {}, null, 2)}
            </pre>
            <Typography.Text type="secondary">symbols: {(state?.symbols || []).join(", ") || "-"}</Typography.Text>
            <div style={{ marginTop: 12 }}>
              {(windows?.windows || []).map((w: any) => (
                <div key={w.window_id} style={{ marginBottom: 8 }}>
                  <Tag color="red">{w.state}</Tag> {w.title}
                  <div style={{ fontSize: 12, color: "#8b9bb0" }}>
                    剩余 {w.remaining_sec}s · {w.window_id}
                    {w.merged_from?.length ? ` · 合并自 ${w.merged_from.length}` : ""}
                    {w.extensions ? ` · 延长×${w.extensions}` : ""}
                  </div>
                  <Button
                    size="small"
                    danger
                    onClick={async () => {
                      const reason = prompt("解除原因（必填）");
                      if (!reason) return;
                      await releaseNewsWindow(w.window_id, reason);
                      message.success("已解除");
                      load();
                    }}
                  >
                    人工解除
                  </Button>
                </div>
              ))}
            </div>
          </Card>

          <Card title="确认数据" style={{ marginBottom: 16 }}>
            {(confirm || []).map((c) => (
              <div key={c.metric_key} style={{ marginBottom: 10 }}>
                <Typography.Text strong>{c.metric_key}</Typography.Text>
                {c.is_eod ? <Tag style={{ marginLeft: 8 }}>EOD</Tag> : null}
                <div style={{ fontSize: 12 }}>as_of: {c.as_of || "-"}</div>
                <pre style={{ fontSize: 11, whiteSpace: "pre-wrap" }}>{JSON.stringify(c.value, null, 2)}</pre>
              </div>
            ))}
            {!confirm?.length && <Typography.Text type="secondary">暂无确认数据（源可能不可达）</Typography.Text>}
          </Card>

          <Card title="数据源健康" style={{ marginBottom: 16 }}>
            <div style={{ marginBottom: 8 }}>Trust: {trust?.data_trust}</div>
            {(trust?.sources || []).map((s: any) => (
              <div key={s.source}>
                <Tag color={s.state === "OK" ? "green" : "orange"}>{s.state}</Tag>
                {s.source}
              </div>
            ))}
          </Card>

          <Drawer
            title="消息情报设置"
            size={480}
            open={settingsOpen}
            onClose={() => setSettingsOpen(false)}
          >
            {settings && (
              <Form
                layout="vertical"
                initialValues={settings}
                key={JSON.stringify(settings)}
                onFinish={saveSettings}
              >
                <Form.Item name="enabled" label="启用消息情报" valuePropName="checked">
                  <Switch />
                </Form.Item>
                <Form.Item name="fed_fomc_enabled" label="Fed FOMC 日历同步" valuePropName="checked">
                  <Switch />
                </Form.Item>
                <Form.Item name="fed_rss_enabled" label="Fed 货币政策 RSS" valuePropName="checked">
                  <Switch />
                </Form.Item>
                <Form.Item name="news_poll_sec" label="RSS 轮询间隔(秒)">
                  <InputNumber min={60} style={{ width: "100%" }} />
                </Form.Item>
                <Form.Item name="enforce_risk" label="强制风控" valuePropName="checked">
                  <Switch />
                </Form.Item>
                <Form.Item name="fail_closed" label="无数据时禁开仓" valuePropName="checked">
                  <Switch />
                </Form.Item>
                <Form.Item name="cancel_open_orders" label="进窗撤开仓单" valuePropName="checked">
                  <Switch />
                </Form.Item>
                <Form.Item name="position_action" label="存量仓动作">
                  <Select
                    options={[
                      { value: "none", label: "none（只禁开/撤单）" },
                      { value: "reduce", label: "reduce（按比例减仓）" },
                      { value: "tighten", label: "tighten（ATR收紧止损）" },
                    ]}
                  />
                </Form.Item>
                <Form.Item name="reduce_ratio" label="减仓比例 (0~1)">
                  <InputNumber min={0} max={1} step={0.1} style={{ width: "100%" }} />
                </Form.Item>
                <Form.Item name="b_max_leverage" label="B级杠杆上限">
                  <InputNumber min={1} max={20} style={{ width: "100%" }} />
                </Form.Item>
                <Form.Item name="vol_release_enabled" label="波动率延长出窗" valuePropName="checked">
                  <Switch />
                </Form.Item>
                <Form.Item name="vol_release_multiple" label="ATR 回落倍数">
                  <InputNumber min={0.5} max={5} step={0.1} style={{ width: "100%" }} />
                </Form.Item>
                <Form.Item name="window_extend_min" label="每次延长(分钟)">
                  <InputNumber min={1} max={120} style={{ width: "100%" }} />
                </Form.Item>
                <Form.Item name="window_max_extensions" label="最多延长次数">
                  <InputNumber min={0} max={10} style={{ width: "100%" }} />
                </Form.Item>
                <Form.Item name="merge_gap_min" label="窗口合并间隔(分钟)">
                  <InputNumber min={0} max={120} style={{ width: "100%" }} />
                </Form.Item>
                <Form.Item name="cooldown_min_a" label="A 冷静期(分钟)">
                  <InputNumber min={1} max={240} style={{ width: "100%" }} />
                </Form.Item>
                <Form.Item name="cooldown_min_b" label="B 冷静期(分钟)">
                  <InputNumber min={1} max={240} style={{ width: "100%" }} />
                </Form.Item>
                <Form.Item name="webhook_rate_per_min" label="Webhook 限流/分">
                  <InputNumber min={1} max={600} style={{ width: "100%" }} />
                </Form.Item>
                <Form.Item label="Webhook HMAC 密钥">
                  <Space orientation="vertical" style={{ width: "100%" }}>
                    <Typography.Text type="secondary">
                      {settings.webhook_secret_configured
                        ? `已配置：${settings.webhook_secret_masked}`
                        : "未配置（本地可无签名推送）"}
                    </Typography.Text>
                    <Button
                      onClick={async () => {
                        const data = await rotateWebhookSecret();
                        Modal.info({
                          title: "新密钥（仅显示一次）",
                          content: (
                            <Typography.Paragraph copyable>{data?.webhook_secret}</Typography.Paragraph>
                          ),
                          width: 560,
                        });
                        load();
                      }}
                    >
                      生成/轮换密钥
                    </Button>
                  </Space>
                </Form.Item>
                <Form.Item label="本机手动推入 Token">
                  <Space orientation="vertical" style={{ width: "100%" }}>
                    <Typography.Text type="secondary">
                      {settings.manual_token_configured ? "已配置（前端内存注入，不落 localStorage）" : "未配置"}
                    </Typography.Text>
                    <Button
                      onClick={async () => {
                        await rotateManualToken();
                        message.success("已轮换 manual token");
                        load();
                      }}
                    >
                      轮换 Token
                    </Button>
                  </Space>
                </Form.Item>
                <Button type="primary" htmlType="submit" block>
                  保存
                </Button>
              </Form>
            )}
          </Drawer>
        </Col>
      </Row>

      <Modal
        title="手动创建事件"
        open={eventOpen}
        onCancel={() => setEventOpen(false)}
        onOk={() => form.submit()}
        destroyOnHidden
      >
        <Form
          form={form}
          layout="vertical"
          initialValues={{ severity: "A", scope: "ALL", category: "MACRO_DATA" }}
          onFinish={async (vals) => {
            const scheduled = vals.scheduled_at ? new Date(vals.scheduled_at) : new Date();
            await createNewsEvent({
              ...vals,
              scheduled_at: scheduled.toISOString(),
              symbols: vals.symbols ? String(vals.symbols).split(",").map((s: string) => s.trim()).filter(Boolean) : [],
            });
            message.success("已创建");
            setEventOpen(false);
            load();
          }}
        >
          <Form.Item name="title" label="标题" rules={[{ required: true }]}>
            <Input />
          </Form.Item>
          <Form.Item name="scheduled_at" label="时间(本地可解析字符串)" rules={[{ required: true }]}>
            <Input placeholder="2026-12-11 19:00:00" />
          </Form.Item>
          <Form.Item name="severity" label="等级">
            <Select options={["A", "B", "C"].map((v) => ({ value: v, label: v }))} />
          </Form.Item>
          <Form.Item name="scope" label="Scope">
            <Select options={["ALL", "SYMBOL", "SYMBOL_SET"].map((v) => ({ value: v, label: v }))} />
          </Form.Item>
          <Form.Item name="symbols" label="symbols(逗号分隔)">
            <Input placeholder="BTC_USDT,ETH_USDT" />
          </Form.Item>
          <Form.Item name="category" label="分类">
            <Select
              options={Object.entries(CATEGORY_LABELS).map(([value, label]) => ({
                value,
                label,
              }))}
            />
          </Form.Item>
        </Form>
      </Modal>
    </div>
  );
}
