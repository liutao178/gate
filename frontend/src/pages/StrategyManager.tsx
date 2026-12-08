import { useEffect, useState } from "react";
import {
  Button,
  Alert,
  Drawer,
  Form,
  Input,
  InputNumber,
  Modal,
  Select,
  Space,
  Switch,
  Table,
  Tag,
  message,
  Steps,
} from "antd";
import {
  createStrategy,
  deleteStrategy,
  getRun,
  getStrategyMetrics,
  getVenue,
  importStrategiesFromGate,
  listStrategies,
  runBacktest,
  runOnce,
  toggleStrategy,
  updateStrategy,
} from "../api/client";
import { useVenue } from "../venue/VenueContext";

const STRATEGY_TYPE_LABELS: Record<string, string> = {
  EMA_PULLBACK: "EMA 趋势回调",
  RSI_REVERSAL: "RSI 反转",
  GRID_DYNAMIC: "动态网格",
  CUSTOM_RULE: "自定义规则",
};

const STRATEGY_TYPE_OPTIONS = Object.entries(STRATEGY_TYPE_LABELS).map(([value, label]) => ({
  value,
  label,
}));

function emptyFormForVenue() {
  const gold = getVenue() === "gold";
  return {
    name: "",
    strategy_type: "EMA_PULLBACK",
    market_type: gold ? "cfd" : "futures",
    symbol: gold ? "XAUUSD" : "BTC_USDT",
    timeframe: "15m",
    enable_ai_filter: !gold,
    risk_per_trade_pct: 0.01,
    target_leverage: gold ? 1 : 2,
    stop_trigger_price_type: gold ? "LAST" : "MARK",
    take_profit_trigger_price_type: gold ? "LAST" : "MARK",
    protection_expiration_seconds: 604800,
    custom_prompt: "",
    params_json: {
      ema_fast: 20,
      ema_slow: 50,
      atr_period: 14,
      sl_atr_mult: 1.5,
      tp_atr_mult: 2.5,
    },
  };
}

const MODE_LABELS: Record<string, string> = {
  off: "off（基线，忽略事件窗）",
  exclude: "exclude（窗内不开仓）",
  only: "only（只统计窗内）",
};

function pct(v: any, d = 1) {
  return `${(Number(v || 0) * 100).toFixed(d)}%`;
}

function NewsCompare({ data }: { data: any }) {
  if (!data) return null;
  const verdict = data.verdict || {};
  const color = verdict.status === "PASS" ? "success" : verdict.status === "FAIL" ? "error" : "warning";
  const segs: [string, any][] = Object.entries(data.segments || {});
  return (
    <div>
      <Alert
        type={color as any}
        showIcon
        style={{ marginBottom: 12 }}
        message={`结论 ${verdict.status}（置信 ${verdict.confidence}）· 建议 position_action ${
          verdict.recommendation === "KEEP" ? "保持当前配置" : "=none"
        }`}
        description={
          <div>
            <div>{verdict.position_action_advice}</div>
            {(verdict.reasons || []).map((r: string) => (
              <div key={r}>· {r}</div>
            ))}
            <div style={{ opacity: 0.7 }}>
              判定（Gate-v1.0.8 §8）：exclude 相对 off 风险调整后收益不劣于基线 且 最大回撤改善；事件窗共 {data.windows} 个。
            </div>
          </div>
        }
      />
      {segs.map(([name, seg]) => (
        <div key={name} style={{ marginBottom: 12 }}>
          <Space style={{ marginBottom: 6 }}>
            <Tag color="purple">{name === "full" ? "全样本" : "测试集"}</Tag>
            <Tag>K线 {seg.candles}</Tag>
            <Tag>窗内K线占比 {pct(seg.window_candle_ratio)}</Tag>
            <Tag>基线窗内样本占比 {pct(seg.baseline_window_sample_ratio)}</Tag>
            <Tag color={seg.verdict?.status === "PASS" ? "green" : seg.verdict?.status === "FAIL" ? "red" : "orange"}>
              {seg.verdict?.status}
            </Tag>
          </Space>
          <Table
            size="small"
            pagination={false}
            rowKey="mode"
            dataSource={Object.entries(seg.modes || {}).map(([mode, r]: [string, any]) => ({ mode, ...r }))}
            columns={[
              { title: "模式", dataIndex: "mode", render: (v: string) => MODE_LABELS[v] || v },
              { title: "收益", render: (_: any, r: any) => Number(r.metrics?.realized_pnl || 0).toFixed(2) },
              { title: "最大回撤", render: (_: any, r: any) => pct(r.metrics?.max_drawdown) },
              { title: "交易数", render: (_: any, r: any) => r.metrics?.trade_count },
              { title: "胜率", render: (_: any, r: any) => pct(r.metrics?.win_rate) },
              { title: "PF", render: (_: any, r: any) => Number(r.metrics?.profit_factor || 0).toFixed(2) },
              { title: "窗内样本占比", dataIndex: "window_sample_ratio", render: (v: number) => pct(v) },
              { title: "被拦信号", dataIndex: "blocked_entries" },
            ]}
          />
        </div>
      ))}
    </div>
  );
}

export default function StrategyManager() {
  const { venue } = useVenue();
  const isGold = venue === "gold";
  const [rows, setRows] = useState<any[]>([]);
  const [open, setOpen] = useState(false);
  const [step, setStep] = useState(0);
  const [editingId, setEditingId] = useState<number | null>(null);
  const [importing, setImporting] = useState(false);
  const [form] = Form.useForm();
  const [cmp, setCmp] = useState<{ name: string; data: any } | null>(null);

  const reload = async () => setRows(await listStrategies());
  useEffect(() => {
    setRows([]);
    reload().catch(console.error);
  }, [venue]);

  const openCreate = () => {
    setEditingId(null);
    form.setFieldsValue(emptyFormForVenue());
    setStep(0);
    setOpen(true);
  };

  const importFromGate = async (overwrite = false) => {
    setImporting(true);
    try {
      const res = await importStrategiesFromGate({
        overwrite_params: overwrite,
        force_symbol: "XAUUSD",
      });
      if (!res.ok) throw new Error(res.message || "import failed");
      const d = res.data || {};
      message.success(
        `已从 Gate 导入：新建 ${d.created ?? 0} · 更新 ${d.updated ?? 0} · 跳过 ${d.skipped ?? 0}`,
      );
      await reload();
    } catch (e: any) {
      message.error(e?.response?.data?.detail || e.message || "导入失败（请确认 Gate 后端已启动）");
    } finally {
      setImporting(false);
    }
  };

  const openEdit = (row: any) => {
    setEditingId(row.id);
    form.setFieldsValue(row);
    setStep(0);
    setOpen(true);
  };

  const save = async () => {
    const values = await form.validateFields();
    if (editingId) {
      await updateStrategy(editingId, values);
      message.success("策略已更新（版本+1）");
    } else {
      await createStrategy({ ...values, status: "PAUSED" });
      message.success("策略已创建");
    }
    setOpen(false);
    reload();
  };

  return (
    <div className="page-wrap">
      <Space style={{ marginBottom: 12 }} wrap>
        <Button type="primary" onClick={openCreate}>
          + 新建自定义策略
        </Button>
        {isGold && (
          <>
            <Button loading={importing} onClick={() => importFromGate(false)}>
              从 Gate 导入模板
            </Button>
            <Button loading={importing} onClick={() => importFromGate(true)}>
              同步 Gate 参数
            </Button>
          </>
        )}
        <Button onClick={() => reload()}>刷新</Button>
      </Space>
      {isGold && (
        <Alert
          type="info"
          showIcon
          style={{ marginBottom: 12 }}
          message="黄金通道：从 Gate 导入的是本地策略副本，启停只影响本通道，不会改动 Gate 的 RUNNING。"
        />
      )}
      <Table
        rowKey="id"
        dataSource={rows}
        columns={[
          { title: "名称", dataIndex: "name" },
          { title: "版本", dataIndex: "version", width: 70 },
          {
            title: "类型",
            dataIndex: "strategy_type",
            render: (v: string) => <Tag>{STRATEGY_TYPE_LABELS[v] || v}</Tag>,
          },
          { title: "交易对", dataIndex: "symbol" },
          { title: "周期", dataIndex: "timeframe" },
          ...(isGold
            ? [
                {
                  title: "来源",
                  render: (_: any, row: any) =>
                    row.source_venue === "gate" ? (
                      <Tag color="blue">Gate #{row.source_strategy_id}</Tag>
                    ) : (
                      <Tag>本地</Tag>
                    ),
                },
              ]
            : []),
          {
            title: "AI",
            dataIndex: "enable_ai_filter",
            render: (v: boolean) => (v ? <Tag color="blue">ON</Tag> : <Tag>OFF</Tag>),
          },
          {
            title: "回测指标",
            render: (_: any, row: any) => {
              const m = row.latest_metric;
              if (!m) return <Tag>无</Tag>;
              return (
                <Space size={4} wrap>
                  <Tag color="purple">{m.source}</Tag>
                  <Tag>PF {Number(m.profit_factor).toFixed(2)}</Tag>
                  <Tag>DD {(Number(m.max_drawdown) * 100).toFixed(1)}%</Tag>
                  <Tag>n={m.trade_count}</Tag>
                </Space>
              );
            },
          },
          {
            title: "启停",
            render: (_, row) => (
              <Switch
                checked={row.status === "RUNNING"}
                onChange={async () => {
                  await toggleStrategy(row.id);
                  reload();
                }}
              />
            ),
          },
          {
            title: "操作",
            render: (_: any, row: any) => (
              <Space wrap>
                {!isGold && (
                  <>
                    <Button
                      size="small"
                      onClick={async () => {
                        const r = await runOnce(row.id);
                        message.loading({ content: `试运行 ${r.run_id}`, key: r.run_id, duration: 0 });
                        for (let i = 0; i < 20; i++) {
                          await new Promise((res) => setTimeout(res, 500));
                          const st = await getRun(r.run_id);
                          if (["SUCCEEDED", "FAILED", "CANCELED"].includes(st.status)) {
                            message.success({ content: `试运行完成：${st.status}`, key: r.run_id });
                            return;
                          }
                        }
                        message.info({ content: "试运行仍在进行，可稍后在审计日志查看", key: r.run_id });
                      }}
                    >
                      试运行
                    </Button>
                    <Button
                      size="small"
                      onClick={async () => {
                        const key = `bt-${row.id}`;
                        message.loading({ content: "回测中…", key, duration: 0 });
                        try {
                          const res = await runBacktest(row.id, { persist: true });
                          if (!res.ok) throw new Error(res.message || "backtest failed");
                          const gate = res.data?.launch_gate;
                          const pf = res.data?.test?.metrics?.profit_factor;
                          message.success({
                            content: `回测完成 PF=${pf} 上线门槛=${gate?.ok ? "通过" : "未过"}`,
                            key,
                          });
                          await reload();
                        } catch (e: any) {
                          message.error({ content: e.message || "回测失败", key });
                        }
                      }}
                    >
                      回测
                    </Button>
                    <Button
                      size="small"
                      onClick={async () => {
                        const key = `btn-${row.id}`;
                        message.loading({
                          content: "事件窗对比回测中（三模式，约十余秒）…",
                          key,
                          duration: 0,
                        });
                        try {
                          const res = await runBacktest(row.id, { persist: true, news_compare: true });
                          if (!res.ok) throw new Error(res.message || "backtest failed");
                          message.success({ content: "对比完成", key });
                          setCmp({ name: row.name, data: res.data?.news_compare });
                          await reload();
                        } catch (e: any) {
                          message.error({ content: e.message || "对比失败", key });
                        }
                      }}
                    >
                      事件窗对比
                    </Button>
                    <Button
                      size="small"
                      onClick={async () => {
                        const metrics = await getStrategyMetrics(row.id);
                        message.info(`历史指标 ${metrics?.length || 0} 条（见最新列）`);
                      }}
                    >
                      指标
                    </Button>
                  </>
                )}
                <Button size="small" onClick={() => openEdit(row)}>
                  编辑
                </Button>
                <Button
                  size="small"
                  danger
                  onClick={async () => {
                    await deleteStrategy(row.id);
                    reload();
                  }}
                >
                  归档
                </Button>
              </Space>
            ),
          },
        ]}
      />

      <Modal
        open={!!cmp}
        width={860}
        title={`事件窗对比回测 · ${cmp?.name || ""}`}
        footer={null}
        onCancel={() => setCmp(null)}
      >
        <NewsCompare data={cmp?.data} />
      </Modal>

      <Drawer
        open={open}
        size={560}
        onClose={() => setOpen(false)}
        title={editingId ? "编辑策略" : "新建策略"}
        extra={
          <Space>
            {step > 0 && <Button onClick={() => setStep(step - 1)}>上一步</Button>}
            {step < 2 ? (
              <Button type="primary" onClick={() => setStep(step + 1)}>
                下一步
              </Button>
            ) : (
              <Button type="primary" onClick={save}>
                保存
              </Button>
            )}
          </Space>
        }
      >
        <Steps
          current={step}
          size="small"
          style={{ marginBottom: 16 }}
          items={[{ title: "基础" }, { title: "参数" }, { title: "AI/风控" }]}
        />
        <Form form={form} layout="vertical" initialValues={emptyFormForVenue()}>
          {step === 0 && (
            <>
              <Form.Item name="name" label="名称" rules={[{ required: true }]}>
                <Input />
              </Form.Item>
              <Form.Item name="strategy_type" label="策略类型">
                <Select options={STRATEGY_TYPE_OPTIONS} />
              </Form.Item>
              <Form.Item name="market_type" label="市场">
                <Select
                  options={
                    isGold
                      ? [{ value: "cfd" }, { value: "forex" }]
                      : [{ value: "futures" }, { value: "spot" }]
                  }
                />
              </Form.Item>
              <Form.Item name="symbol" label="交易对">
                <Select
                  options={(isGold ? ["XAUUSD", "XAGUSD", "EURUSD"] : ["BTC_USDT", "ETH_USDT", "SOL_USDT"]).map(
                    (v) => ({ value: v }),
                  )}
                />
              </Form.Item>
              <Form.Item name="timeframe" label="周期">
                <Select options={["5m", "15m", "1h", "4h"].map((v) => ({ value: v }))} />
              </Form.Item>
            </>
          )}
          {step === 1 && (
            <>
              <Form.Item name={["params_json", "ema_fast"]} label="EMA Fast">
                <InputNumber style={{ width: "100%" }} />
              </Form.Item>
              <Form.Item name={["params_json", "ema_slow"]} label="EMA Slow">
                <InputNumber style={{ width: "100%" }} />
              </Form.Item>
              <Form.Item name={["params_json", "atr_period"]} label="ATR Period">
                <InputNumber style={{ width: "100%" }} />
              </Form.Item>
              <Form.Item name={["params_json", "sl_atr_mult"]} label="止损 ATR 倍数">
                <InputNumber style={{ width: "100%" }} step={0.1} />
              </Form.Item>
              <Form.Item name={["params_json", "tp_atr_mult"]} label="止盈 ATR 倍数">
                <InputNumber style={{ width: "100%" }} step={0.1} />
              </Form.Item>
            </>
          )}
          {step === 2 && (
            <>
              <Form.Item name="enable_ai_filter" label="启用 AI 研判" valuePropName="checked">
                <Switch />
              </Form.Item>
              <Form.Item name="custom_prompt" label="自定义 Prompt">
                <Input.TextArea rows={3} maxLength={2000} />
              </Form.Item>
              <Form.Item name="risk_per_trade_pct" label="单笔风险占比">
                <InputNumber style={{ width: "100%" }} step={0.001} min={0.001} max={0.1} />
              </Form.Item>
              <Form.Item name="target_leverage" label="目标杠杆">
                <InputNumber style={{ width: "100%" }} min={1} max={50} />
              </Form.Item>
              <Form.Item name="stop_trigger_price_type" label="止损触发价类型">
                <Select options={["LAST", "MARK", "INDEX"].map((v) => ({ value: v }))} />
              </Form.Item>
              <Form.Item name="take_profit_trigger_price_type" label="止盈触发价类型">
                <Select options={["LAST", "MARK", "INDEX"].map((v) => ({ value: v }))} />
              </Form.Item>
              <Form.Item name="protection_expiration_seconds" label="保护单过期(秒)">
                <InputNumber style={{ width: "100%" }} min={3600} max={2592000} />
              </Form.Item>
            </>
          )}
        </Form>
      </Drawer>
    </div>
  );
}
