import { useEffect, useState } from "react";
import { Alert, Card, Col, Form, Row, Select, Space, Tag, Typography } from "antd";
import { useSnapshot } from "../state/SnapshotContext";

const pct = (value: unknown) => `${Number((Number(value) * 100).toFixed(3))}%`;

export default function RiskSummary({ info, selected, locked, profileLabels }: {
  info: Record<string, any>; selected: string; locked: boolean; profileLabels: Record<string, string>;
}) {
  const { overview } = useSnapshot();
  const form = Form.useFormInstance();
  const [now, setNow] = useState(() => Date.now() / 1000);
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now() / 1000), 5000);
    return () => window.clearInterval(timer);
  }, []);
  const fresh = overview?.execution_mode === info.execution_mode && Math.abs(overview?.snapshot_ts - now) < 30;
  const exchange = info.execution_mode !== "DRY_RUN";
  const positions = fresh ? overview.positions : null;
  const missing = positions?.filter((item: { protection_order_id?: string }) => !item.protection_order_id).length;
  const preset = info.risk_presets?.[selected];
  const saved = info.risk_profile;
  const distance = overview?.liq_min_room_pct;
  const checks = fresh && [
    ["交易通道", overview.kill_switch ? "已急停" : overview.trading_ready ? "已就绪" : "未就绪"],
    ["账户对账", exchange ? overview.reconcile_ok ? "已通过" : "待核对" : "不适用"],
    ["今日已实现盈亏", `${Number(overview.today_pnl).toFixed(2)} USDT`],
    ["当前名义敞口", pct(overview.exposure_pct)],
    ["最近强平距离", !exchange ? "不适用" : !positions?.length ? "无持仓" : distance == null ? "待核实" : `${Number(distance).toFixed(2)}%`],
    ["强平监控", exchange ? overview.liq_level ?? "未知" : "不适用"],
    ["交易所止损记录", !exchange ? "不适用" : !positions?.length ? "无持仓" : missing ? `${missing} 笔缺少编号` : `${positions.length} 笔有编号`],
    ["强平自动处置", !exchange ? "不适用" : info.margin_auto_reduce ? "已配置" : "仅告警"],
  ];
  return <Card title="账户安全中心" style={{ marginBottom: 12 }} extra={<Tag>{info.execution_mode ?? "读取中"}</Tag>}>
    {!saved && <Alert type="warning" showIcon title="等待支持风险模式的 Gate 后端，风控设置暂为只读。" />}
    {info.execution_mode && <>
      <Space wrap style={{ marginBottom: 12 }}>
        <Tag color="blue">已保存：{profileLabels[saved] ?? "原有配置"}</Tag>
        <span>日亏熔断 {pct(info.daily_loss_limit_pct)} 或 {Number(info.daily_max_loss_usdt)} USDT，取较低值</span>
        <span>杠杆上限 {Number(info.max_leverage)}×</span><span>最多 {info.max_open_positions} 仓</span>
      </Space>
      {checks ? <Row gutter={[12, 12]}>{checks.map(([label, value]) => <Col key={label} xs={12} lg={6}>
        <Typography.Text type="secondary">{label}</Typography.Text><div><strong>{value}</strong></div>
      </Col>)}</Row> : <Alert type="warning" title="实时快照缺失或已过期，无法确认保护状态。" />}
      {fresh && exchange && (missing > 0 || !overview.reconcile_ok || overview.liq_level !== "NORMAL" ||
        (positions?.length && distance == null) || !info.margin_auto_reduce || !Number(info.min_liq_distance_pct)) ?
        <Alert style={{ marginTop: 12 }} type="warning" showIcon title="请核对对账结果、强平保护及交易所止损记录。" /> : null}
      <Typography.Paragraph type="secondary" style={{ marginTop: 12 }}>
        止损编号来自本地持仓，不代表交易所已确认挂单有效。风控仅针对 Gate 主交易，不改变实验室模拟账户。
      </Typography.Paragraph>
      {saved && <Form.Item name="risk_profile" label="风险模式 · 保存后用于新开仓" style={{ marginBottom: 8 }}>
        <Select disabled={locked} style={{ maxWidth: 340 }} options={Object.entries(profileLabels).map(([value, label]) => ({ value, label }))}
          onChange={(value) => {
            const limits = info.risk_presets[value];
            if (!limits) return;
            form.setFieldsValue({
              max_leverage: Math.min(Number(form.getFieldValue("max_leverage")), Number(limits.max_leverage)),
              daily_loss_limit_pct: Math.min(Number(form.getFieldValue("daily_loss_limit_pct")), Number(limits.daily_loss_limit_pct)),
              margin_auto_reduce: true, liq_auto_lower_leverage: true, protective_order_priority: true,
              min_liq_distance_pct: Number(form.getFieldValue("min_liq_distance_pct")) || 0.08,
            });
          }} />
      </Form.Item>}
      {preset ? <div>止损预算：单笔 ≤ {pct(preset.single)}，组合 ≤ {pct(preset.total)}。日亏 ≤ {pct(preset.daily_loss_limit_pct)}，杠杆 ≤ {Number(preset.max_leverage)}×。保留更低上限，不保证跳空或费用后的实际损失。</div>
        : <div>自定义沿用策略单笔风险和全局红线，不叠加预设的组合止损预算。</div>}
      {locked && saved && <Typography.Text type="warning">实盘及切换实盘期间风控只读，须在非实盘环境单独保存调整。</Typography.Text>}
    </>}
  </Card>;
}
