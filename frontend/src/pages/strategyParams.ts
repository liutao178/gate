/**
 * 各策略类型的参数表。
 *
 * 「参数」这一步以前不管选哪种类型都只显示 EMA 那五个字段——选 RSI 反转时看到的是 EMA 参数，
 * RSI 的阈值、网格的上下沿在界面上根本改不了。这里按 `strategy_engine.py` 的实际读取逻辑
 * 为每种类型列出字段与默认值，页面只负责渲染。
 *
 * 约定：
 *  - `key` 必须与 `evaluate_strategy` / `compute_snapshot` 读取的键名一致；
 *  - `hint` 写「是什么 + 改了会怎样」，不复述字段名；
 *  - `defaults` 只用于「该键缺失时补一个默认值」，编辑已有策略时不会覆盖旧值。
 */

export type ParamField = {
  key: string;
  label: string;
  hint: string;
  /** 允许留空（后端会退回自动取值，例如网格上下沿用布林轨）。 */
  optional?: boolean;
  min?: number;
  max?: number;
  step?: number;
  /** 留空时输入框里的提示。 */
  placeholder?: string;
};

export type StrategyParamSpec = {
  fields: ParamField[];
  /** 缺失时补的默认值（含 rules/combine/direction 这类非数值键）。 */
  defaults: Record<string, unknown>;
};

const stopLoss: ParamField = {
  key: "sl_atr_mult",
  label: "止损 ATR 倍数",
  hint: "止损距离 = ATR × 该倍数。倍数越大越不容易被噪声扫掉，但单笔亏损上限也越大（仓位由「单笔风险占比」反算）。默认 1.5。",
  min: 0.1,
  max: 10,
  step: 0.1,
};

const takeProfit: ParamField = {
  key: "tp_atr_mult",
  label: "止盈 ATR 倍数",
  hint: "止盈距离 = ATR × 该倍数。它与止损倍数之比≈盈亏比（默认 2.5 / 1.5 ≈ 1.67）。",
  min: 0.1,
  max: 20,
  step: 0.1,
};

const atrPeriod: ParamField = {
  key: "atr_period",
  label: "ATR 周期",
  hint: "ATR（平均真实波幅）的统计长度，代表近期波动大小。止损/止盈距离都按 ATR 的倍数算，改它等于改止损止盈。默认 14。",
  min: 2,
  max: 200,
};

/** 自定义规则的可用指标：与 `compute_snapshot` 输出的数值字段一一对应。 */
export const CUSTOM_RULE_INDICATORS = [
  { value: "close", label: "收盘价" },
  { value: "ema_fast", label: "EMA 快线" },
  { value: "ema_slow", label: "EMA 慢线" },
  { value: "rsi", label: "RSI" },
  { value: "atr", label: "ATR" },
  { value: "boll_lower", label: "布林下轨" },
  { value: "boll_mid", label: "布林中轨" },
  { value: "boll_upper", label: "布林上轨" },
  { value: "volume", label: "成交量" },
  { value: "volume_ma", label: "成交量均线" },
];

export const STRATEGY_PARAM_SPECS: Record<string, StrategyParamSpec> = {
  EMA_PULLBACK: {
    fields: [
      {
        key: "ema_fast",
        label: "EMA 快线周期",
        hint: "指数移动平均的快线。回调策略要求价格回到快线附近才入场；数值越小越灵敏、信号越多。默认 20。",
        min: 2,
        max: 200,
      },
      {
        key: "ema_slow",
        label: "EMA 慢线周期",
        hint: "用来判断大方向：快线在慢线上方只做多、下方只做空。默认 50，应大于快线周期。",
        min: 3,
        max: 400,
      },
      {
        key: "pullback_atr_tol",
        label: "回调容差（ATR 倍数）",
        hint: "价格离快线多近才算「回调到位」，以 ATR 为单位。0.5 表示距离在半个 ATR 以内就认为到位；调大更容易触发，但入场价更差。默认 0.5。",
        min: 0,
        max: 5,
        step: 0.1,
      },
      atrPeriod,
      stopLoss,
      takeProfit,
    ],
    defaults: {
      ema_fast: 20,
      ema_slow: 50,
      pullback_atr_tol: 0.5,
      atr_period: 14,
      sl_atr_mult: 1.5,
      tp_atr_mult: 2.5,
    },
  },

  RSI_REVERSAL: {
    fields: [
      {
        key: "rsi_period",
        label: "RSI 周期",
        hint: "RSI 的统计长度。周期越短越灵敏、假信号越多；默认 14。",
        min: 2,
        max: 100,
      },
      {
        key: "rsi_oversold",
        label: "超卖阈值（做多）",
        hint: "RSI 低于该值视为超卖，配合跌破布林下轨才做多。默认 30。",
        min: 1,
        max: 49,
      },
      {
        key: "rsi_overbought",
        label: "超买阈值（做空）",
        hint: "RSI 高于该值视为超买，配合突破布林上轨才做空。默认 70，必须大于超卖阈值。",
        min: 51,
        max: 99,
      },
      {
        key: "boll_period",
        label: "布林带周期",
        hint: "布林带中轨的均线长度，上下轨 = 中轨 ± 2 个标准差。默认 20。",
        min: 5,
        max: 200,
      },
      atrPeriod,
      stopLoss,
      takeProfit,
    ],
    defaults: {
      rsi_period: 14,
      rsi_oversold: 30,
      rsi_overbought: 70,
      boll_period: 20,
      atr_period: 14,
      sl_atr_mult: 1.2,
      tp_atr_mult: 2.0,
    },
  },

  GRID_DYNAMIC: {
    fields: [
      {
        key: "grid_lower",
        label: "网格下沿",
        hint: "价格跌到这里给做多信号。留空则自动用当前布林下轨，随行情滚动，不用手填。填了就固定该价位，行情跑远后可能长期不触发。",
        optional: true,
        placeholder: "留空 = 用布林下轨",
      },
      {
        key: "grid_upper",
        label: "网格上沿",
        hint: "价格涨到这里给做空信号。留空则自动用当前布林上轨；必须大于下沿。",
        optional: true,
        placeholder: "留空 = 用布林上轨",
      },
      {
        key: "boll_period",
        label: "布林带周期",
        hint: "留空上下沿时用它算布林轨（中轨均线长度）。默认 20。",
        min: 5,
        max: 200,
      },
      atrPeriod,
      stopLoss,
      takeProfit,
    ],
    defaults: {
      boll_period: 20,
      atr_period: 14,
      sl_atr_mult: 1.5,
      tp_atr_mult: 2.5,
    },
  },

  CUSTOM_RULE: {
    fields: [atrPeriod, stopLoss, takeProfit],
    defaults: {
      combine: "AND",
      direction: "LONG",
      rules: [],
      atr_period: 14,
      sl_atr_mult: 1.5,
      tp_atr_mult: 2.5,
    },
  },
};

/** 未知类型也返回一个空表，避免页面崩。 */
export function paramSpecFor(strategyType?: string): StrategyParamSpec {
  return STRATEGY_PARAM_SPECS[strategyType ?? ""] ?? { fields: [], defaults: {} };
}
