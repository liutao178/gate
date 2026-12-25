import { useCallback, useEffect, useState } from "react";
import { Button, Card, ConfigProvider, Form, Input, InputNumber, Modal, Select, Space, Switch, Tabs, Tag, Typography, message } from "antd";
import {
  getAutoSizeChecklist,
  getSettings,
  probeAutoSize,
  putSettings,
  testGate,
  testMt5,
  testOpenAI,
} from "../api/client";
import { useVenue } from "../venue/useVenue";
import RiskSummary from "./RiskSummary";

const profileLabels: Record<string, string> = {
  CUSTOM: "自定义", CONSERVATIVE: "保守型", BALANCED: "稳健型", GROWTH: "进取型",
};

const PROVIDER_PRESETS: Record<string, { base_url: string; model: string }> = {
  openai: { base_url: "https://api.openai.com/v1", model: "gpt-4o-mini" },
  deepseek: { base_url: "https://api.deepseek.com/v1", model: "deepseek-reasoner" },
};

export default function SystemSettings() {
  const { venue } = useVenue();
  const [form] = Form.useForm();
  const [loading, setLoading] = useState(false);
  const [info, setInfo] = useState<Record<string, any>>({});
  const mode = Form.useWatch("execution_mode", form) ?? info.execution_mode;
  const profile = Form.useWatch("risk_profile", form) ?? info.risk_profile;
  const locked = !info.risk_profile || info.execution_mode === "LIVE" || mode === "LIVE";
  const limits = info.risk_presets?.[profile];

  // Shows whether a credential is stored and its masked value (never the full secret).
  const keyStatus = (mask?: string | null) =>
    mask ? (
      <span>
        <Tag color="green">已配置</Tag>
        <Typography.Text code>{mask}</Typography.Text>
        <Typography.Text type="secondary">（留空表示不修改）</Typography.Text>
      </span>
    ) : (
      <Tag color="red">未配置</Tag>
    );

  const load = useCallback(async () => {
    const s = await getSettings();
    setInfo(s);
    if (venue === "gold") {
      form.setFieldsValue({
        ...s,
        mt5_password: "",
        symbol_map_json_text: JSON.stringify(s.symbol_map_json || {}, null, 2),
      });
      return;
    }
    form.setFieldsValue({
      ...s,
      openai_api_key: "",
      gate_testnet_api_key: "",
      gate_testnet_api_secret: "",
      gate_live_api_key: "",
      gate_live_api_secret: "",
      confirm_live: "",
    });
  }, [form, venue]);

  useEffect(() => {
    load().catch(console.error);
  }, [load]);

  const save = async () => {
    const values = await form.validateFields();
    const body: Record<string, unknown> = { ...values };
    if (venue === "gold") {
      delete body.mt5_password_configured;
      delete body.mt5_password_mask;
      delete body.mt5_status;
      delete body.venue;
      if (typeof body.symbol_map_json_text === "string") {
        try {
          body.symbol_map_json = JSON.parse(body.symbol_map_json_text || "{}");
        } catch {
          message.error("品种映射 JSON 无效");
          return;
        }
        delete body.symbol_map_json_text;
      }
      if (!body.mt5_password) delete body.mt5_password;
    } else {
      delete body.openai_api_key_configured;
      delete body.openai_api_key_mask;
      delete body.gate_testnet_configured;
      delete body.gate_live_configured;
      for (const k of Object.keys(body)) if (k.endsWith("_mask")) delete body[k];
      delete body.gate_status;
      delete body.ai_calls_used_today;
      delete body.ai_tokens_used_today;
      delete body.ai_cost_used_today_usd;
      delete body.boot_stage;
      delete body.bind_host;
      for (const k of [
        "openai_api_key",
        "gate_testnet_api_key",
        "gate_testnet_api_secret",
        "gate_live_api_key",
        "gate_live_api_secret",
        "confirm_live",
      ]) {
        if (!body[k]) delete body[k];
      }
      if (mode !== "DRY_RUN" || info.execution_mode !== "DRY_RUN") delete body.account_equity_usdt;
      for (const key of Object.keys(body)) {
        if (String(body[key]) === String(info[key]) || (!form.isFieldTouched(key) && key !== "risk_profile")) {
          delete body[key];
        }
      }
      if (body.risk_profile) {
        const confirmed = await new Promise<boolean>((resolve) => Modal.confirm({
          title: `确认切换至${profileLabels[profile]}？`,
          content: `日亏比例 ${Number(values.daily_loss_limit_pct) * 100}%，最大杠杆 ${Number(values.max_leverage)}×。${limits ? "将启用强平预检、自动处置、自动降杠杆及保护性平仓优先。" : "将移除预设单笔与组合止损预算上限。"}预算仅约束新开仓；强平自动处置也可能对已有仓位减仓或平仓。`,
          okText: "确认保存", cancelText: "取消", onOk: () => resolve(true), onCancel: () => resolve(false),
        }));
        if (!confirmed) return;
      }
    }
    setLoading(true);
    try {
      const res = await putSettings(body);
      if (!res.ok) throw new Error(res.message || "save failed");
      message.success("设置已保存");
      await load();
    } catch (e: any) {
      const detail = e?.response?.data?.detail;
      message.error(Array.isArray(detail) ? detail.map((item) => item.msg).join("；") : detail || e.message || "保存失败");
    } finally {
      setLoading(false);
    }
  };

  if (venue === "gold") {
    return (
      <div className="page-wrap">
        <Typography.Paragraph type="secondary">
          黄金通道设置：独立于 Gate。策略从 Gate 导入后在本通道启停；MT5 下单链路后续接入。
        </Typography.Paragraph>
        <Form form={form} layout="vertical" onFinish={save}>
          <Card title="执行与导入" style={{ marginBottom: 12 }}>
            <Form.Item name="execution_mode" label="执行模式">
              <Select options={["DRY_RUN", "LIVE"].map((v) => ({ value: v }))} />
            </Form.Item>
            <Form.Item name="default_symbol" label="默认品种">
              <Input placeholder="XAUUSD" />
            </Form.Item>
            <Form.Item name="gate_api_base" label="Gate API 地址（导入模板用）">
              <Input placeholder="http://127.0.0.1:8000" />
            </Form.Item>
            <Form.Item
              name="symbol_map_json_text"
              label="品种映射 JSON（Gate 符号 → MT5 符号）"
              extra='例如 {"BTC_USDT":"XAUUSD"}；导入时可强制全部写成 XAUUSD'
            >
              <Input.TextArea rows={5} />
            </Form.Item>
          </Card>
          <Card title="MT5 连接" style={{ marginBottom: 12 }}>
            <Space style={{ marginBottom: 8 }}>
              <Tag color={info.mt5_status === "VERIFIED" ? "green" : "orange"}>
                状态 {info.mt5_status || "UNVERIFIED"}
              </Tag>
              {keyStatus(info.mt5_password_mask)}
            </Space>
            <Form.Item name="mt5_terminal_path" label="终端路径（可选）">
              <Input placeholder="C:\\Program Files\\MetaTrader 5\\terminal64.exe" />
            </Form.Item>
            <Form.Item name="mt5_login" label="账号">
              <InputNumber style={{ width: "100%" }} />
            </Form.Item>
            <Form.Item name="mt5_password" label="交易密码">
              <Input.Password placeholder="留空表示不修改" />
            </Form.Item>
            <Form.Item name="mt5_server" label="服务器">
              <Input placeholder="DLSMarkets-Live / DLSMarkets-Live2" />
            </Form.Item>
            <Button
              onClick={async () => {
                try {
                  const res = await testMt5();
                  if (!res.ok) throw new Error(res.message || "MT5 探测失败");
                  message.success(res.message || "MT5 已连通");
                  await load();
                } catch (e: any) {
                  message.error(e?.response?.data?.detail || e.message || "MT5 探测失败");
                }
              }}
            >
              测试 MT5
            </Button>
          </Card>
          <Button type="primary" htmlType="submit" loading={loading}>
            保存
          </Button>
        </Form>
      </div>
    );
  }

  return (
    <div className="page-wrap">
      <Typography.Paragraph type="secondary">
        本机免登录，仅 127.0.0.1 可访问。交易经 Gate REST/WS 直连，无 MCP。
      </Typography.Paragraph>
      <Form form={form} layout="vertical" onFinish={save}>
        <Card title="交易模式与行情源" style={{ marginBottom: 12 }}>
          <Form.Item name="execution_mode" label="执行模式">
            <Select
              options={["DRY_RUN", "TESTNET", "LIVE"].map((v) => ({ value: v, disabled: v === "LIVE" && !info.risk_profile }))}
              onChange={(mode) => {
                if (mode === "TESTNET" || mode === "LIVE") {
                  form.setFieldValue("mock_market", false);
                }
              }}
            />
          </Form.Item>
          <Form.Item
            noStyle
            shouldUpdate={(prev, cur) => prev.execution_mode !== cur.execution_mode}
          >
            {() => {
              const mode = form.getFieldValue("execution_mode");
              const locked = mode === "TESTNET" || mode === "LIVE";
              return (
                <Form.Item
                  name="mock_market"
                  label="Mock 仿真行情"
                  valuePropName="checked"
                  extra={locked ? "Testnet/Live 自动关闭，仅 Dry-Run 可用" : undefined}
                >
                  <Switch disabled={locked} />
                </Form.Item>
              );
            }}
          </Form.Item>
          <Form.Item name="confirm_live" label="切 Live 确认（输入 CONFIRM LIVE）">
            <Input placeholder="CONFIRM LIVE" />
          </Form.Item>
        </Card>

        <RiskSummary info={info} selected={profile} locked={locked} profileLabels={profileLabels} />
        <details style={{ marginBottom: 12 }}>
          <summary style={{ cursor: "pointer", padding: 12 }}>高级风控设置 · 全局红线与强平距离</summary>
          <ConfigProvider componentDisabled={locked}>
        <Card title="全局硬风控红线" style={{ marginBottom: 12 }}>
          <Space wrap size="large">
            <Form.Item name="account_equity_usdt" label="Dry-Run 权益">
              <InputNumber style={{ width: 160 }} disabled={locked || mode !== "DRY_RUN" || info.execution_mode !== "DRY_RUN"} />
            </Form.Item>
            <Form.Item name="daily_loss_limit_pct" label="日亏熔断比例">
              <InputNumber style={{ width: 160 }} step={0.01} min={0.01} max={Number(limits?.daily_loss_limit_pct ?? 0.05)} />
            </Form.Item>
            <Form.Item name="strategy_daily_loss_pct" label="单策略日亏比例">
              <InputNumber style={{ width: 160 }} step={0.01} min={0.01} max={0.03} />
            </Form.Item>
            <Form.Item name="max_open_positions" label="最大持仓数">
              <InputNumber style={{ width: 160 }} />
            </Form.Item>
            <Form.Item name="max_leverage" label="最大杠杆">
              <InputNumber style={{ width: 160 }} min={1} max={limits ? Number(limits.max_leverage) : undefined} />
            </Form.Item>
            <Form.Item name="max_exposure_multiple" label="敞口倍数">
              <InputNumber style={{ width: 160 }} step={0.1} />
            </Form.Item>
            <Form.Item name="max_price_deviation_pct" label="限价偏离阈值">
              <InputNumber style={{ width: 160 }} step={0.001} />
            </Form.Item>
            <Form.Item name="max_slippage_pct" label="市价滑点保护">
              <InputNumber style={{ width: 160 }} step={0.001} />
            </Form.Item>
            <Form.Item name="max_unprotected_ms" label="无保护窗口 ms">
              <InputNumber style={{ width: 160 }} min={500} max={3000} />
            </Form.Item>
            <Form.Item name="funding_rate_max" label="资金费拒开阈值">
              <InputNumber style={{ width: 160 }} step={0.0001} />
            </Form.Item>
            <Form.Item name="cooldown_seconds" label="冷却秒数">
              <InputNumber style={{ width: 160 }} />
            </Form.Item>
            <Form.Item name="auto_flatten_on_drift" label="漂移自动平仓" valuePropName="checked">
              <Switch />
            </Form.Item>
            <Form.Item
              name="margin_auto_reduce"
              label="强平风险自动处置"
              valuePropName="checked"
              tooltip="强平距离进入 CRITICAL 时自动减仓（全仓）/ 全平（逐仓），进入 FLATTEN 时全平。关闭时只发告警 LIQ_ACTION_PENDING，不下单。默认开启（上 LIVE 前的决定），仅 TESTNET/LIVE"
            >
              <Switch disabled={locked || !!limits} />
            </Form.Item>
            <Form.Item name="margin_reduce_ratio" label="单次减仓上限" tooltip="全仓单次最多减掉当前仓位的比例">
              <InputNumber style={{ width: 160 }} min={0.1} max={1} step={0.1} />
            </Form.Item>
          </Space>
        </Card>

        <Card title="强平距离防护（距强平价 = |标记价 − 强平价| / 标记价）" style={{ marginBottom: 12 }}>
          <Typography.Paragraph type="secondary">
            取所有仓位中最小的距离。需满足 关注 &gt; 预警 &gt; 临界 &gt; 全平，且减仓目标距离必须大于预警距离。
            预警及以上禁止新开仓。仅 TESTNET/LIVE 生效；保证金率现在只做告警。
          </Typography.Paragraph>
          <Space wrap size="large">
            <Form.Item name="liq_watch_distance_pct" label="关注 WATCH">
              <InputNumber style={{ width: 140 }} min={0.01} max={0.9} step={0.01} />
            </Form.Item>
            <Form.Item name="liq_warn_distance_pct" label="预警 WARN（禁开仓）">
              <InputNumber style={{ width: 160 }} min={0.01} max={0.9} step={0.01} />
            </Form.Item>
            <Form.Item name="liq_critical_distance_pct" label="临界 CRITICAL（减仓/全平）">
              <InputNumber style={{ width: 180 }} min={0.005} max={0.9} step={0.005} />
            </Form.Item>
            <Form.Item
              name="liq_flatten_distance_pct"
              label="全平 FLATTEN"
              tooltip="50x 全仓的最小可达距离约 1.5%，默认值需要行情大幅波动才会触发"
            >
              <InputNumber style={{ width: 140 }} min={0.001} max={0.9} step={0.005} />
            </Form.Item>
            <Form.Item
              name="liq_target_distance_pct"
              label="减仓目标距离"
              tooltip="必须大于预警距离，否则减仓后仍处于预警区"
            >
              <InputNumber style={{ width: 140 }} min={0.01} max={0.9} step={0.01} />
            </Form.Item>
            <Form.Item
              name="min_liq_distance_pct"
              label="开仓最低强平距离"
              tooltip="开仓前按杠杆估算（逐仓）的强平距离低于该值则拒单 LIQ_TOO_CLOSE；0 表示关闭开仓前的强平校验"
            >
              <InputNumber style={{ width: 160 }} min={limits ? 0.01 : 0} max={0.9} step={0.01} />
            </Form.Item>
            <Form.Item
              name="stop_to_liq_ratio_max"
              label="止损/强平距离上限"
              tooltip="止损距离超过 预估强平距离 × 该比例 则拒单 STOP_BEYOND_LIQ（止损应先于强平触发）"
            >
              <InputNumber style={{ width: 160 }} min={0.1} max={1} step={0.1} />
            </Form.Item>
            <Form.Item
              name="liq_auto_lower_leverage"
              label="自动降杠杆"
              valuePropName="checked"
              tooltip="开仓前强平距离校验不通过时，先把杠杆降到刚好满足的整数杠杆再下单（仓位数量按风险预算算，与杠杆无关，降杠杆只会占用更多保证金）；降到 1x 仍不满足才拒单"
            >
              <Switch disabled={locked || !!limits} />
            </Form.Item>
            <Form.Item
              name="liq_maintenance_rate_assumed"
              label="估算维持保证金率"
              tooltip="开仓前估算用，取偏保守的值。Testnet BTC_USDT 实测约 0.475%，默认 0.5%"
            >
              <InputNumber style={{ width: 160 }} min={0.001} max={0.1} step={0.0005} />
            </Form.Item>
            <Form.Item name="liq_reduce_cooldown_sec" label="处置冷却秒数">
              <InputNumber style={{ width: 140 }} min={5} max={3600} />
            </Form.Item>
            <Form.Item name="liq_monitor_interval_sec" label="监控周期秒数">
              <InputNumber style={{ width: 140 }} min={1} max={60} />
            </Form.Item>
          </Space>
        </Card>

          </ConfigProvider>
        </details>
        <Card title="AI 调用预算" style={{ marginBottom: 12 }}>
          <Space wrap size="large">
            <Form.Item name="ai_max_calls_per_minute" label="每分钟调用">
              <InputNumber style={{ width: 140 }} />
            </Form.Item>
            <Form.Item name="ai_max_concurrency" label="并发">
              <InputNumber style={{ width: 140 }} />
            </Form.Item>
            <Form.Item name="ai_daily_call_limit" label="日调用上限">
              <InputNumber style={{ width: 140 }} />
            </Form.Item>
            <Form.Item name="ai_daily_token_limit" label="日 Token 上限">
              <InputNumber style={{ width: 160 }} />
            </Form.Item>
            <Form.Item name="ai_daily_cost_limit_usd" label="日费用上限 USD">
              <InputNumber style={{ width: 140 }} />
            </Form.Item>
            <Form.Item name="ai_timeout_ms" label="AI 超时 ms">
              <InputNumber style={{ width: 140 }} min={1000} max={30000} />
            </Form.Item>
            <Form.Item name="ai_failure_policy" label="AI 故障策略">
              <Select options={["BLOCK_OPEN", "LOCAL_RULES"].map((v) => ({ value: v }))} />
            </Form.Item>
          </Space>
        </Card>

        <Card title="Gate 写入限流与优先级" style={{ marginBottom: 12 }}>
          <Space wrap size="large">
            <Form.Item name="gate_write_min_interval_ms" label="下单最小间隔 ms（≥10）">
              <InputNumber style={{ width: 160 }} min={10} />
            </Form.Item>
            <Form.Item name="gate_cancel_min_interval_ms" label="撤单最小间隔 ms（≥5）">
              <InputNumber style={{ width: 160 }} min={5} />
            </Form.Item>
            <Form.Item name="gate_rate_limit_backoff_ms" label="429 退避 ms">
              <InputNumber style={{ width: 160 }} />
            </Form.Item>
            <Form.Item name="protective_order_priority" label="保护性平仓优先" valuePropName="checked">
              <Switch disabled={locked || !!limits} />
            </Form.Item>
          </Space>
        </Card>

        <Card title="连接配置" style={{ marginBottom: 12 }}>
          <Tabs
            items={[
              {
                key: "ai",
                label: "AI 供应商",
                children: (
                  <>
                    <Form.Item name="ai_provider" label="AI 供应商">
                      <Select
                        options={[
                          { value: "openai", label: "OpenAI" },
                          { value: "deepseek", label: "DeepSeek" },
                        ]}
                        onChange={(v) => {
                          const preset = PROVIDER_PRESETS[v];
                          if (preset) {
                            form.setFieldsValue({ openai_base_url: preset.base_url, openai_model: preset.model });
                          }
                        }}
                      />
                    </Form.Item>
                    <Form.Item name="openai_api_key" label="AI API Key" extra={keyStatus(info.openai_api_key_mask)}>
                      <Input.Password />
                    </Form.Item>
                    <Form.Item name="openai_base_url" label="Base URL">
                      <Input />
                    </Form.Item>
                    <Form.Item name="openai_model" label="模型名">
                      <Input />
                    </Form.Item>
                    <Button
                      onClick={async () => {
                        const res = await testOpenAI();
                        if (res.ok) message.success(`AI OK ${res.data.provider}/${res.data.model} ${res.data.latency_ms}ms`);
                        else message.error(res.data?.error || res.message || "AI 测试失败");
                      }}
                    >
                      测试 AI 连通性
                    </Button>
                  </>
                ),
              },
              {
                key: "gate",
                label: "Gate 连接",
                children: (
                  <>
                    <Form.Item name="gate_testnet_base_url" label="Gate Testnet Base URL">
                      <Input />
                    </Form.Item>
                    <Form.Item name="gate_live_base_url" label="Gate Live Base URL">
                      <Input />
                    </Form.Item>
                    <Form.Item
                      name="gate_testnet_api_key"
                      label="Testnet API Key"
                      extra={
                        <>
                          {keyStatus(info.gate_testnet_api_key_mask)}
                          <div>
                            <Typography.Text type="secondary">
                              使用 Gate「模拟交易」专用 Key，Base URL 为 https://api-testnet.gateapi.io/api/v4；实盘 Key 会报 INVALID_KEY。
                            </Typography.Text>
                          </div>
                        </>
                      }
                    >
                      <Input.Password />
                    </Form.Item>
                    <Form.Item
                      name="gate_testnet_api_secret"
                      label="Testnet API Secret"
                      extra={keyStatus(info.gate_testnet_api_secret_mask)}
                    >
                      <Input.Password />
                    </Form.Item>
                    <Form.Item name="gate_live_api_key" label="Live API Key" extra={keyStatus(info.gate_live_api_key_mask)}>
                      <Input.Password />
                    </Form.Item>
                    <Form.Item
                      name="gate_live_api_secret"
                      label="Live API Secret"
                      extra={keyStatus(info.gate_live_api_secret_mask)}
                    >
                      <Input.Password />
                    </Form.Item>
                    <Button
                      onClick={async () => {
                        const res = await testGate();
                        const probes = res.data?.credential_probes || {};
                        const tn = probes.TESTNET;
                        const lv = probes.LIVE;
                        const parts: string[] = [`模式 ${res.data?.status || "?"}`];
                        if (tn?.configured) {
                          parts.push(tn.ok ? `Testnet OK` : `Testnet 失败: ${tn.error || "unknown"}`);
                        } else {
                          parts.push("Testnet 未配置");
                        }
                        if (lv?.configured) {
                          parts.push(lv.ok ? `Live OK` : `Live 失败: ${lv.error || "unknown"}`);
                        } else {
                          parts.push("Live 未配置");
                        }
                        if (tn?.hint) parts.push(tn.hint);
                        const text = parts.join(" · ");
                        if (res.ok && (!tn?.configured || tn.ok) && (!lv?.configured || lv.ok)) {
                          message.success(text);
                        } else {
                          message.warning(text || res.data?.error || res.message || "Gate 未通过");
                        }
                        console.log("Gate credential probes", probes);
                      }}
                    >
                      测试 Gate 连通性（含 Testnet/Live Key）
                    </Button>
                    <Typography.Paragraph type="secondary" style={{ marginTop: 12, marginBottom: 0 }}>
                      Live Key 创建建议：只勾选合约交易、关闭提现、绑定 IP 白名单。即使当前是 DRY_RUN，上方按钮也会真实探测已保存的
                      Testnet/Live Key（只读 GET）。
                    </Typography.Paragraph>
                  </>
                ),
              },
            ]}
          />
        </Card>

        <Card title="告警配置" style={{ marginBottom: 12 }}>
          <Form.Item name="alert_webhook_url" label="Webhook URL（可选）">
            <Input placeholder="https://..." />
          </Form.Item>
          <Form.Item name="alert_silence_seconds" label="同类告警静默秒数">
            <InputNumber style={{ width: 160 }} min={60} />
          </Form.Item>
        </Card>

        <Card title="条件单 auto_size Testnet 核对" style={{ marginBottom: 12 }}>
          <Typography.Paragraph type="secondary">
            Live 前请在 Testnet 逐项核对 PRD §9.1；仅预览 payload 不会真实下单。
          </Typography.Paragraph>
          <Space>
            <Button
              onClick={async () => {
                const data = await getAutoSizeChecklist();
                message.info(`核对项 ${data.items?.length || 0} 条`);
                console.log(data.items);
              }}
            >
              查看核对清单
            </Button>
            <Button
              onClick={async () => {
                const res = await probeAutoSize({ dry_run_only: true, side: "LONG" });
                if (res.ok) message.success("已生成 auto_size payload（见控制台）");
                else message.error(res.message || "失败");
                console.log(res.data);
              }}
            >
              预览 auto_size Payload
            </Button>
          </Space>
        </Card>

        <Button type="primary" htmlType="submit" loading={loading}>
          保存设置
        </Button>
      </Form>
    </div>
  );
}
