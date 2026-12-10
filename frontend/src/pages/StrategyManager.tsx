import { useEffect, useState, type ReactNode } from "react";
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
  Tooltip,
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
import { QuestionCircleOutlined } from "@ant-design/icons";
import { useVenue } from "../venue/useVenue";
import {
  MARKET_TYPE_LABEL,
  METRIC_SOURCE_LABEL,
  STRATEGY_TYPE_LABEL,
  TIMEFRAME_LABEL,
  TRIGGER_PRICE_TYPE_LABEL,
  label,
} from "../utils/labels";
import { CUSTOM_RULE_INDICATORS, paramSpecFor } from "./strategyParams";

const STRATEGY_TYPE_OPTIONS = Object.entries(STRATEGY_TYPE_LABEL).map(([value, label]) => ({
  value,
  label,
}));

/**
 * 参数名后面的问号提示。
 *
 * 这些参数里有一半是「改一下结果就变、但不会报错」的类型（ATR 倍数、风险占比、触发价类型），
 * 表单上只有名字没法判断该填多少，所以把语义、单位和影响写在提示里。
 * 组件放在模块作用域，避免每次渲染重建（react-refresh / hooks 规则）。
 */
function Hint({ text }: { text: ReactNode }) {
  return (
    <Tooltip title={<div style={{ fontSize: 12, lineHeight: 1.6, maxWidth: 280 }}>{text}</div>}>
      <QuestionCircleOutlined style={{ marginLeft: 4, color: "#8b9bb0", cursor: "help" }} />
    </Tooltip>
  );
}

/** 表单标签：中文名 + 问号提示。 */
function labelHint(text: string, hint: ReactNode) {
  return (
    <span style={{ whiteSpace: "nowrap" }}>
      {text}
      <Hint text={hint} />
    </span>
  );
}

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
    params_json: { ...paramSpecFor("EMA_PULLBACK").defaults },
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
        title={`结论 ${verdict.status}（置信 ${verdict.confidence}）· 建议 position_action ${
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
  // 参数步骤按类型渲染。这里用显式 state 而不是 Form.useWatch：步骤 0 的字段在
  // 切到第 2 步时会被卸载，useWatch 在卸载后拿不到值，参数表就不会跟着类型换。
  const [strategyType, setStrategyType] = useState<string>("EMA_PULLBACK");

  // 切换到某类型时，只为「缺失的键」补默认值；编辑已有策略时不会盖掉它的旧参数。
  useEffect(() => {
    if (!open) return;
    const { defaults } = paramSpecFor(strategyType);
    const current = (form.getFieldValue("params_json") as Record<string, unknown>) || {};
    const next = { ...current };
    let changed = false;
    for (const [k, v] of Object.entries(defaults)) {
      if (next[k] === undefined) {
        next[k] = v;
        changed = true;
      }
    }
    if (changed) form.setFieldValue(["params_json"], next);
  }, [open, strategyType, form]);

  const reload = async () => setRows(await listStrategies());
  useEffect(() => {
    setRows([]);
    reload().catch(console.error);
  }, [venue]);

  const openCreate = () => {
    setEditingId(null);
    setStrategyType("EMA_PULLBACK");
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
    setStrategyType(row.strategy_type || "EMA_PULLBACK");
    form.setFieldsValue(row);
    setStep(0);
    setOpen(true);
  };

  const save = async () => {
    let values: any;
    try {
      values = await form.validateFields();
    } catch (err: any) {
      // 校验失败时字段可能在别的步骤上，直接把用户带过去，否则点了保存像没反应
      const firstName = err?.errorFields?.[0]?.name;
      const top = Array.isArray(firstName) ? String(firstName[0]) : String(firstName ?? "");
      if (["name", "strategy_type", "market_type", "symbol", "timeframe"].includes(top)) setStep(0);
      else if (top === "params_json") setStep(1);
      else setStep(2);
      return;
    }
    // 空的数值框会变成 null，后端 `float(params.get("x"))` 会直接报错 → 提交前剔除空值
    const params: Record<string, unknown> = {};
    for (const [k, v] of Object.entries((values.params_json || {}) as Record<string, unknown>)) {
      if (v === null || v === undefined || v === "") continue;
      params[k] = v;
    }
    const payload = { ...values, params_json: params };
    try {
      if (editingId) {
        await updateStrategy(editingId, payload);
        message.success("策略已更新（版本+1）");
      } else {
        await createStrategy({ ...payload, status: "PAUSED" });
        message.success("策略已创建");
      }
    } catch (err: any) {
      // 后端拒绝的理由（409 运行中 / 400 网格不许实盘等）要让人看到，不能只落在控制台
      const detail = err?.response?.data?.detail;
      message.error(typeof detail === "string" ? detail : err?.message || "保存失败");
      return;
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
          title="黄金通道：从 Gate 导入的是本地策略副本，启停只影响本通道，不会改动 Gate 的 RUNNING。"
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
            render: (v: string) => <Tag title={v}>{label(STRATEGY_TYPE_LABEL, v)}</Tag>,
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
            render: (v: boolean) => (v ? <Tag color="blue">开</Tag> : <Tag>关</Tag>),
          },
          {
            title: "回测指标",
            render: (_: any, row: any) => {
              const m = row.latest_metric;
              if (!m) return <Tag>无</Tag>;
              return (
                <Space size={4} wrap>
                  <Tag color="purple" title={m.source}>{label(METRIC_SOURCE_LABEL, m.source)}</Tag>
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
                {row.status === "RUNNING" ? (
                  // 后端对 RUNNING 的策略直接 409（防止边跑边改参数与在途仓/挂单错配），
                  // 所以这里就不给点——而不是点完再报一个控制台错误。
                  <Tooltip title="运行中的策略不允许编辑，请先暂停（右侧开关）">
                    <span>
                      <Button size="small" disabled>
                        编辑
                      </Button>
                    </span>
                  </Tooltip>
                ) : (
                  <Button size="small" onClick={() => openEdit(row)}>
                    编辑
                  </Button>
                )}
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
          <div style={{ display: step === 0 ? undefined : "none" }}>
            <>
              <Form.Item name="name" label="名称" rules={[{ required: true }]}>
                <Input />
              </Form.Item>
              <Form.Item
                name="strategy_type"
                label={labelHint(
                  "策略类型",
                  <div>
                    <b>EMA 趋势回调</b>：价格回调到快线附近、且趋势一致时入场
                    <br />
                    <b>RSI 反转</b>：RSI 超买/超卖且价格触及布林轨时反向入场
                    <br />
                    <b>动态网格</b>：在网格上下沿分批入场
                    <br />
                    <b>自定义规则</b>：按 params_json 里的规则判断
                  </div>,
                )}
              >
                <Select
                  options={STRATEGY_TYPE_OPTIONS}
                  onChange={(v: string) => setStrategyType(v)}
                />
              </Form.Item>
              <Form.Item
                name="market_type"
                label={labelHint(
                  "市场",
                  "合约支持双向与保护单；现货只做多，空头信号会被直接丢弃（spot_short_unsupported）。",
                )}
              >
                <Select
                  options={
                    isGold
                      ? [
                          { value: "cfd", label: label(MARKET_TYPE_LABEL, "cfd") },
                          { value: "forex", label: label(MARKET_TYPE_LABEL, "forex") },
                        ]
                      : [
                          { value: "futures", label: label(MARKET_TYPE_LABEL, "futures") },
                          { value: "spot", label: label(MARKET_TYPE_LABEL, "spot") },
                        ]
                  }
                />
              </Form.Item>
              <Form.Item
                name="symbol"
                label={labelHint("交易对", "策略只评估这一个标的；信号里的 symbol 必须与行情源一致，否则不会产生事件。")}
              >
                <Select
                  options={(isGold ? ["XAUUSD", "XAGUSD", "EURUSD"] : ["BTC_USDT", "ETH_USDT", "SOL_USDT"]).map(
                    (v) => ({ value: v }),
                  )}
                />
              </Form.Item>
              <Form.Item
                name="timeframe"
                label={labelHint(
                  "周期",
                  "在这条周期的 K 线上评估信号。周期越长信号越少、噪声越低；越短越灵敏，但更容易被手续费和噪声吃掉。",
                )}
              >
                <Select
                  options={["5m", "15m", "1h", "4h"].map((v) => ({
                    value: v,
                    label: label(TIMEFRAME_LABEL, v),
                  }))}
                />
              </Form.Item>
            </>
          </div>
          <div style={{ display: step === 1 ? undefined : "none" }}>
            <>
              {paramSpecFor(strategyType).fields.map((f) => (
                <Form.Item
                  key={f.key}
                  name={["params_json", f.key]}
                  label={labelHint(f.label, f.hint)}
                  rules={f.optional ? [] : [{ required: true, message: `请填写${f.label}` }]}
                >
                  <InputNumber
                    style={{ width: "100%" }}
                    min={f.min}
                    max={f.max}
                    step={f.step}
                    placeholder={f.placeholder}
                  />
                </Form.Item>
              ))}

              {strategyType === "CUSTOM_RULE" && (
                <>
                  <Form.Item
                    name={["params_json", "combine"]}
                    label={labelHint("条件组合方式", "多条规则之间是「全部满足」还是「任一满足」；单条规则时无影响。")}
                  >
                    <Select
                      options={[
                        { value: "AND", label: "全部满足（AND）" },
                        { value: "OR", label: "任一满足（OR）" },
                      ]}
                    />
                  </Form.Item>
                  <Form.Item
                    name={["params_json", "direction"]}
                    label={labelHint("命中后的方向", "规则全部（或任一）成立时给出的信号方向；现货只做多，做空信号会被丢弃。")}
                  >
                    <Select
                      options={[
                        { value: "LONG", label: "做多" },
                        { value: "SHORT", label: "做空" },
                      ]}
                    />
                  </Form.Item>
                  <Form.List name={["params_json", "rules"]}>
                    {(fields, { add, remove }) => (
                      <>
                        <div style={{ fontSize: 12, color: "#8b9bb0", marginBottom: 6 }}>
                          规则（指标 与 阈值 比较，命中率=所有条件成立）
                        </div>
                        {fields.map(({ key, name, ...rest }) => (
                          <Space key={key} align="baseline" style={{ display: "flex", marginBottom: 8 }}>
                            <Form.Item {...rest} name={[name, "indicator"]} rules={[{ required: true, message: "选指标" }]}>
                              <Select
                                style={{ width: 130 }}
                                placeholder="指标"
                                options={CUSTOM_RULE_INDICATORS}
                              />
                            </Form.Item>
                            <Form.Item {...rest} name={[name, "op"]}>
                              <Select
                                style={{ width: 64 }}
                                options={[
                                  { value: ">", label: ">" },
                                  { value: "<", label: "<" },
                                  { value: "==", label: "=" },
                                ]}
                              />
                            </Form.Item>
                            <Form.Item {...rest} name={[name, "threshold"]} rules={[{ required: true, message: "填阈值" }]}>
                              <InputNumber style={{ width: 110 }} placeholder="阈值" />
                            </Form.Item>
                            <Button type="text" danger onClick={() => remove(name)}>
                              删除
                            </Button>
                          </Space>
                        ))}
                        <Button block onClick={() => add({ op: ">", threshold: 0 })}>
                          + 添加一条规则
                        </Button>
                      </>
                    )}
                  </Form.List>
                </>
              )}
            </>
          </div>

          <div style={{ display: step === 2 ? undefined : "none" }}>
            <>
              <Form.Item
                name="enable_ai_filter"
                label={labelHint(
                  "启用 AI 研判",
                  "开仓信号先交 AI 审批，通过后才进硬风控。AI 只能否决、或微调止损止盈倍数，不会改数量/杠杆/方向。",
                )}
                valuePropName="checked"
              >
                <Switch />
              </Form.Item>
              <Form.Item
                name="custom_prompt"
                label={labelHint(
                  "自定义 Prompt",
                  "作为输入附加给 AI 研判（最多 2000 字），用来说明你的偏好，例如「避免追高」「只看趋势延续」。留空用默认提示词，不影响风控。",
                )}
              >
                <Input.TextArea rows={3} maxLength={2000} />
              </Form.Item>
              <Form.Item
                name="risk_per_trade_pct"
                label={labelHint(
                  "单笔风险占比",
                  "单笔最多亏账户权益的多少（0.01 = 1%）。系统据此反算下单数量，仍受全局硬风控上限约束；调大等于放大仓位。",
                )}
              >
                <InputNumber style={{ width: "100%" }} step={0.001} min={0.001} max={0.1} />
              </Form.Item>
              <Form.Item
                name="target_leverage"
                label={labelHint(
                  "目标杠杆",
                  "下单时希望设置的杠杆。实际会被全局 max_leverage、强平距离预检和新闻窗口上限压低，这里填大不保证真的用大。",
                )}
              >
                <InputNumber style={{ width: "100%" }} min={1} max={50} />
              </Form.Item>
              <Form.Item
                name="stop_trigger_price_type"
                label={labelHint(
                  "止损触发价类型",
                  "条件单用哪个价格判断是否触发：标记价抗插针、最新成交价贴近盘口、指数价是跨所加权。仅在下真单时生效，DRY_RUN 不挂单。",
                )}
              >
                <Select
                  options={["LAST", "MARK", "INDEX"].map((v) => ({
                    value: v,
                    label: label(TRIGGER_PRICE_TYPE_LABEL, v),
                  }))}
                />
              </Form.Item>
              <Form.Item
                name="take_profit_trigger_price_type"
                label={labelHint(
                  "止盈触发价类型",
                  "同上，作用于止盈条件单。两边用不同类型时，极端行情下可能先后差一档触发。",
                )}
              >
                <Select
                  options={["LAST", "MARK", "INDEX"].map((v) => ({
                    value: v,
                    label: label(TRIGGER_PRICE_TYPE_LABEL, v),
                  }))}
                />
              </Form.Item>
              <Form.Item
                name="protection_expiration_seconds"
                label={labelHint(
                  "保护单有效期",
                  "止损/止盈条件单的存活时间，到期未触发会自动失效，需要重新挂。Gate 最短 1 天（86400），默认 7 天（604800）。",
                )}
              >
                <InputNumber style={{ width: "100%" }} min={3600} max={2592000} />
              </Form.Item>
            </>
          </div>
        </Form>
      </Drawer>
    </div>
  );
}
