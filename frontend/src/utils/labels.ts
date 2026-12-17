/**
 * 内部代码 → 中文展示名。
 *
 * 后端所有状态字段存的都是英文代码（`AI_REJECTED`、`cross`、`BT_NEWS_ONLY` …），表格里原样
 * 展示等于让人背字典。这里集中放展示用的映射，页面只调用 `label(map, value)`。
 *
 * 三条约定：
 *  - **未收录的代码原样返回**，不要改成"未知"。新增枚举时先让它在页面上出现，再决定怎么翻译。
 *  - 展示中文的同时，页面用 `title={原始代码}` 保留原值（鼠标悬停可见），排查问题不用回头查库。
 *  - 只做展示。任何逻辑判断（比较、筛选、着色规则）都继续用原始代码，不要用中文串比较。
 *
 * 钱相关的强状态（执行模式、平仓原因、最终动作）故意保留代码痕迹，翻译里带上原文或颜色，
 * 避免"实盘"和"模拟"被看成同一个词。
 */

export type LabelMap = Record<string, string>;

/** 取中文名；空值给 "-"，未收录的代码原样返回。 */
export function label(map: LabelMap, code: unknown): string {
  if (code === null || code === undefined || code === "") return "-";
  const key = String(code);
  return map[key] ?? key;
}

/** 方向：信号 / 审计用。下单方向用 `ORDER_SIDE_LABEL`。 */
export const SIGNAL_LABEL: LabelMap = {
  LONG: "做多",
  SHORT: "做空",
  NONE: "无信号",
};

/** 方向：委托 / 成交用（Gate 用 BUY/SELL）。 */
export const ORDER_SIDE_LABEL: LabelMap = {
  BUY: "买入",
  SELL: "卖出",
  LONG: "做多",
  SHORT: "做空",
};

/** 审计日志 `final_action`：这条信号最后怎么了。 */
export const FINAL_ACTION_LABEL: LabelMap = {
  ORDER_PLACED: "已下单",
  AI_REJECTED: "AI 否决",
  RISK_REJECTED: "风控拦截",
  REVERSE_EXIT: "反向信号，已先平仓",
  NO_SIGNAL: "未产生动作",
  POSITION_CLOSED: "已平仓",
  POSITION_REDUCED: "已减仓",
  LOCAL_STOP_TRIGGERED: "本地止损，已平仓",
  LOCAL_TP_TRIGGERED: "本地止盈，已平仓",
  NEWS_WINDOW_ENTER: "进入新闻风控窗口",
  NEWS_WINDOW_EXIT: "退出新闻风控窗口",
  NEWS_WINDOW_RELEASE: "新闻窗口解除",
  NEWS_WINDOW_REDUCE: "新闻窗口减仓",
  NEWS_WINDOW_TIGHTEN: "新闻窗口收紧止损",
  NEWS_COOLDOWN_ENTER: "进入新闻冷却期",
};

/** 颜色语气，供 Tag / 文字着色（与 `FINAL_ACTION_LABEL` 的取值一一对应）。 */
export type Tone = "ok" | "warn" | "bad" | "muted";

export const FINAL_ACTION_TONE: Record<string, Tone> = {
  ORDER_PLACED: "ok",
  AI_REJECTED: "warn",
  RISK_REJECTED: "bad",
  REVERSE_EXIT: "warn",
  NO_SIGNAL: "muted",
  POSITION_CLOSED: "muted",
  POSITION_REDUCED: "muted",
  LOCAL_STOP_TRIGGERED: "bad",
  LOCAL_TP_TRIGGERED: "ok",
  NEWS_WINDOW_ENTER: "warn",
  NEWS_WINDOW_EXIT: "muted",
  NEWS_WINDOW_RELEASE: "muted",
  NEWS_WINDOW_REDUCE: "warn",
  NEWS_WINDOW_TIGHTEN: "warn",
  NEWS_COOLDOWN_ENTER: "warn",
};

/** Tag 需要的 antd 颜色名。 */
export const TONE_COLOR: Record<Tone, string> = {
  ok: "green",
  warn: "orange",
  bad: "red",
  muted: "default",
};

/** 审计日志 `trigger_source`：这次决策是谁触发的。 */
export const TRIGGER_SOURCE_LABEL: LabelMap = {
  STRATEGY_SIGNAL: "策略信号",
  FAST_SIGNAL: "快速信号",
  MANUAL_TEST: "手动试跑",
  LOCAL_STOP: "本地止损",
  LOCAL_TP: "本地止盈",
  NEWS_INTEL: "新闻情报",
};

/** `audit_logs.ai_status`：AI 这一步有没有真的发生。 */
export const AI_STATUS_LABEL: LabelMap = {
  SKIPPED_PRECHECK: "前置风控拦截，未调用 AI",
  AI_TIMEOUT: "模型请求超时",
  AI_CIRCUIT: "模型熔断中",
  AI_NO_KEY: "未配置密钥",
  AI_INVALID_RESPONSE: "模型返回格式异常",
  AI_CONNECTION: "模型连接失败",
  OK: "AI 已研判",
  LOCAL_RULES: "本地规则替代",
  MOCK: "模拟研判",
  AI_UNAVAILABLE: "AI 不可用",
  AI_BUDGET_EXHAUSTED: "AI 预算用尽",
};

/** 风控拒绝码（`RiskGuard` / NewsIntel）→ 原因。 */
export const RISK_REASON_LABEL: LabelMap = {
  SYMBOL_OCCUPIED: "同品种已有仓位，禁止叠加或反向开仓",
  SYMBOL_PENDING: "同品种存在未完成订单或交易意图",
  RESIDUAL_PROTECTION_ORDER: "同品种仍有条件单，禁止开仓",
  OWNERSHIP_UNVERIFIED: "无法核实交易所仓位或订单归属",
  RESUME_REQUIRED: "唤醒检查未完成或信号已过期",
  MAX_LEVERAGE: "超过杠杆上限",
  MAX_POSITIONS: "已达持仓数量上限",
  MAX_OPEN_ORDERS: "已达挂单数量上限",
  DAILY_ORDERS: "已达当日订单上限",
  POSITION_CAP: "单品种剩余额度不足",
  TOTAL_CAP: "总持仓额度不足",
  EXPOSURE_MULTIPLE: "敞口倍数限制",
  RISK_BUDGET: "风险预算不足以交易最小数量",
  OK: "通过",
  KILL_SWITCH: "紧急停止开关已打开",
  RECONCILE_REQUIRED: "与交易所对账未通过",
  MARKET_STALE: "行情过期，暂停开仓",
  DUPLICATE_INTENT: "重复下单意图已被拦截",
  SYMBOL_NOT_ALLOWED: "该币种不在白名单",
  DUAL_PLUS_FORBIDDEN: "双向持仓模式不允许",
  EXPOSURE_EXCEEDED: "敞口/单笔风险超过上限",
  PRICE_INVALID: "价格异常或偏离过大",
  FUNDING_TOO_HIGH: "资金费率过高",
  COOLDOWN: "连续亏损后处于冷静期",
  STOP_INVALID: "止损价不合法",
  DAILY_LOSS_LIMIT: "当日亏损已达上限",
  LIQ_PRICE_UNKNOWN: "强平价未知，拒绝开仓",
  AI_BUDGET_EXHAUSTED: "AI 预算已用尽",
  NEWS_WINDOW_BLOCK: "处于新闻风控窗口",
  NEWS_BLOCK: "处于新闻风控窗口",
  REVERSE_SIGNAL_EXIT: "信号反向，已先平仓",
  LOCAL_STOP: "本地止损",
  LOCAL_TP: "本地止盈",
  // 以下不是 `RiskGuard` 的拒绝码，而是“没走到下单/被环境挡住”时写在同一列的说明。
  TRADE_REJECTED_MOCK_MARKET: "仿真行情下不允许真实下单",
  POSITION_MODE_UNSUPPORTED: "交易所持仓模式与当前配置不匹配",
  LEVERAGE_SET_FAILED: "杠杆设置失败",
  OK_ANALYSIS_ONLY: "仅分析，不实际下单",
  CONFIRM_LIVE: "切到实盘需要人工确认",
  "news_intel.window_enter": "新闻事件窗开启",
};

/** 策略信号原因码 → 人话。 */
export const SIGNAL_REASON_LABEL: LabelMap = {
  ema_pullback_long: "价格回调到快线附近，且快线在慢线上方",
  ema_pullback_short: "价格反弹到快线附近，且快线在慢线下方",
  no_ema_pullback: "价格未回调到快线，入场条件不满足",
  rsi_oversold_boll: "RSI 超卖，且价格跌破布林下轨",
  rsi_overbought_boll: "RSI 超买，且价格升破布林上轨",
  no_rsi_reversal: "RSI 未进入极值区，反转条件不满足",
  grid_near_lower: "价格接近网格下沿",
  grid_near_upper: "价格接近网格上沿",
  grid_below_mid: "价格位于网格中轴下方",
  grid_idle: "价格处在网格中性区间",
  custom_rule_hit: "命中自定义规则",
  custom_rule_miss: "未命中自定义规则",
  empty_custom_rules: "自定义规则为空",
  not_ready: "K 线不足，指标尚未就绪",
  insufficient_candles: "K 线数量不足，无法计算指标",
  spot_short_unsupported: "现货通道不支持做空",
  STOP_LOSS: "最新标记价已触及止损价",
  TAKE_PROFIT: "最新标记价已触及止盈价",
};

/** 委托状态（`trade_orders.status`）。 */
export const ORDER_STATUS_LABEL: LabelMap = {
  CREATED: "已创建",
  OPEN: "挂单中",
  ACKNOWLEDGED: "已受理",
  ACKED: "已受理",
  PARTIALLY_FILLED: "部分成交",
  FILLED: "已成交",
  CANCELED: "已撤销",
  CANCELLED: "已撤销",
  CLOSED: "已结束",
  REJECTED: "被拒单",
  UNKNOWN: "状态未知",
};

export const ORDER_STATUS_TONE: Record<string, Tone> = {
  CREATED: "muted",
  OPEN: "warn",
  ACKNOWLEDGED: "warn",
  ACKED: "warn",
  PARTIALLY_FILLED: "warn",
  FILLED: "ok",
  CANCELED: "muted",
  CANCELLED: "muted",
  CLOSED: "muted",
  REJECTED: "bad",
  UNKNOWN: "bad",
};

/** 下单通道（`trade_orders.exec_channel`）：这笔单是谁发起的。 */
export const EXEC_CHANNEL_LABEL: LabelMap = {
  GATE_API: "交易所 API",
  MANUAL_CLOSE: "手动平仓",
  LOCAL_STOP: "本地止损",
  LOCAL_TP: "本地止盈",
  SIGNAL_EXIT: "信号反向退出",
  NEWS_INTEL: "新闻情报",
  EXCHANGE_PROTECTION: "交易所保护单",
  KILL_SWITCH: "全局急停",
  MARGIN_REDUCE: "保证金降仓",
  AUTO_FLATTEN: "自动清仓",
  UNPROTECTED_TIMEOUT: "无保护单超时",
};

/** 有效方式（`trade_orders.time_in_force`）。 */
export const TIF_LABEL: LabelMap = {
  GTC: "撤单前一直有效",
  IOC: "立即成交否则撤销",
  FOK: "全部成交否则撤销",
  POC: "只做挂单",
};

/** 执行模式。保留英文原文，避免"模拟/实盘"被看混。 */
export const EXECUTION_MODE_LABEL: LabelMap = {
  DRY_RUN: "模拟（DRY_RUN）",
  TESTNET: "测试网（TESTNET）",
  LIVE: "实盘（LIVE）",
};

/** 持仓状态（`positions.status`）。 */
export const POSITION_STATUS_LABEL: LabelMap = {
  OPEN: "持仓中",
  OPENING: "开仓中",
  CLOSING: "平仓中",
  CLOSED: "已平仓",
};

/** 持仓模式（`positions.position_mode`）。 */
export const POSITION_MODE_LABEL: LabelMap = {
  single: "单向持仓",
  dual_plus: "双向持仓",
};

/** 保证金模式（`positions.pos_margin_mode`）。 */
export const MARGIN_MODE_LABEL: LabelMap = {
  cross: "全仓",
  isolated: "逐仓",
};

/** 平仓原因（`positions.close_reason`）。 */
export const CLOSE_REASON_LABEL: LabelMap = {
  MANUAL_CLOSE: "手动平仓",
  STOP_LOSS_LOCAL: "本地止损",
  TAKE_PROFIT_LOCAL: "本地止盈",
  REVERSE_SIGNAL: "信号反向，先平后开",
  UNPROTECTED_TIMEOUT: "无保护单超时，强制平仓",
  NEWS_REDUCE: "新闻风控减仓",
  LIQUIDATION: "被交易所强平",
  ADL: "交易所自动减仓(ADL)",
  EXCHANGE_CLOSED: "交易所侧已平仓",
  LIQ_FLATTEN: "距强平过近，强制清仓",
  LIQ_CRITICAL: "距强平过近，降仓",
  UNKNOWN_LEGACY: "历史数据（未记录原因）",
};

/**
 * 拆分风控 / 平仓原因（`risk_reason` 列的取值）。
 *
 * 这一列不是纯代码：可能是 `KILL_SWITCH`，也可能是 `STOP_LOSS_LOCAL pnl=-1.2285`、
 * `severity=A`。代码段调表翻译，参数段原样保留（长小数收尾只留 4 位）。
 */
export function splitReason(code: unknown): { head: string; rest: string; text?: string } {
  if (code == null || code === "") return { head: "", rest: "" };
  const s = String(code);
  const head = s.split(/\s+/, 1)[0];
  const rest = s.slice(head.length).replace(/(\d+\.\d{4})\d+/g, "$1");
  return { head, rest, text: RISK_REASON_LABEL[head] ?? CLOSE_REASON_LABEL[head] };
}

/** 原因列直接可用的单行文本（代码翻中文，参数跟在后面）。 */
export function reasonLabel(code: unknown): string {
  const { head, rest, text } = splitReason(code);
  if (!head) return "-";
  return `${text ?? head}${rest}`;
}

/** 对账触发方式（`reconciliation_runs.trigger`）。 */
export const RECONCILE_TRIGGER_LABEL: LabelMap = {
  BOOT: "启动时",
  PERIODIC: "定时",
  EVENT: "事件触发",
};

/** 告警级别。 */
export const ALERT_LEVEL_LABEL: LabelMap = {
  P0: "P0 紧急",
  P1: "P1 警告",
};

/** 告警事件键（`alerts.event_key`）。 */
export const ALERT_EVENT_LABEL: LabelMap = {
  AI_CIRCUIT: "AI 熔断",
  BOOT_RECONCILE_FAIL: "启动对账失败",
  DAILY_REPORT: "每日日报",
  KILL_SWITCH_CANCEL_FAILED: "急停撤单失败",
  LIQ_ACTION_PENDING: "强平动作未完成",
  LIQ_CRITICAL: "距强平过近（降仓）",
  LIQ_FLATTEN: "距强平过近（清仓）",
  LIQ_LOCAL_DRIFT: "强平价本地与交易所不一致",
  LIQ_PRICE_UNKNOWN: "强平价缺失",
  LIQ_WARN: "距强平偏近",
  MARGIN_AUTO_REDUCE: "保证金自动降仓",
  MARGIN_MONITOR_ERROR: "保证金监控异常",
  MARGIN_RISK: "保证金风险",
  MISSING_STOP: "持仓缺少止损",
  ORPHAN_ADOPTED: "交易所孤儿仓位已接管",
  ORPHAN_POSITION: "发现交易所孤儿仓位",
  POSITION_LIQUIDATED: "仓位被强平",
  PRIVATE_WS_DOWN: "私有 WS 断开",
  RECONCILE_DRIFT: "对账发现漂移",
  RESIDUAL_PROTECTION_ORDER: "残留保护单",
  SLIPPAGE_EXCEEDED: "平仓滑点超限",
  TP_ORDER_FAILED: "止盈单失败",
  UNPROTECTED_ORDERS: "存在无保护仓位",
  UNPROTECTED_TIMEOUT: "无保护窗口超时",
  WINDOW_RECOVERY_FAILED: "新闻窗口恢复失败",
  WS_DISCONNECT: "行情 WS 断开",
};

/** 策略类型。 */
export const STRATEGY_TYPE_LABEL: LabelMap = {
  EMA_PULLBACK: "EMA 趋势回调",
  RSI_REVERSAL: "RSI 反转",
  GRID_DYNAMIC: "动态网格",
  CUSTOM_RULE: "自定义规则",
};

/** 策略状态（`strategies.status`）。 */
export const STRATEGY_STATUS_LABEL: LabelMap = {
  RUNNING: "运行中",
  PAUSED: "已暂停",
  ARCHIVED: "已归档",
};

/** 市场类型。 */
export const MARKET_TYPE_LABEL: LabelMap = {
  futures: "合约",
  spot: "现货",
  cfd: "差价合约",
  forex: "外汇",
};

/** K 线周期。 */
export const TIMEFRAME_LABEL: LabelMap = {
  "1m": "1 分钟",
  "5m": "5 分钟",
  "15m": "15 分钟",
  "30m": "30 分钟",
  "1h": "1 小时",
  "4h": "4 小时",
  "1d": "1 天",
};

/** 条件单触发价类型（Gate `price_type` 0/1/2）。 */
export const TRIGGER_PRICE_TYPE_LABEL: LabelMap = {
  LAST: "最新成交价",
  MARK: "标记价",
  INDEX: "指数价",
};

/** 回测指标来源（`strategy_metrics.source`）。 */
export const METRIC_SOURCE_LABEL: LabelMap = {
  BACKTEST: "回测",
  BT_NEWS_ONLY: "回测·仅事件窗",
  BT_NEWS_EXCL: "回测·排除事件窗",
};

/** 新闻等级（A 影响最大）。 */
export const NEWS_SEVERITY_LABEL: LabelMap = {
  A: "A 级",
  B: "B 级",
  C: "C 级",
  D: "D 级",
};

/** 新闻影响范围。 */
export const NEWS_SCOPE_LABEL: LabelMap = {
  ALL: "全部品种",
  SYMBOL: "指定品种",
  CRYPTO: "加密",
  GOLD: "黄金",
};

/** NewsIntel 阶段（`bus.news_intel.phase`）。ALERT ONLY 表示关掉了强制风控。 */
export const NEWS_PHASE_LABEL: LabelMap = {
  IDLE: "空闲",
  IN_WINDOW: "事件窗口内",
  COOLDOWN: "冷却期",
  ALERTING: "告警带",
  CLOSED: "已结束",
  "ALERT ONLY": "仅告警（不拦截）",
};

/** NewsIntel 窗口状态（`ni_window_state.state`）。 */
export const NEWS_WINDOW_STATE_LABEL: LabelMap = {
  SCHEDULED: "待触发",
  IN_WINDOW: "生效中",
  COOLDOWN: "冷却中",
  CLOSED: "已结束",
};

/** 数据可信度（`bus.news_intel.data_trust`）。 */
export const DATA_TRUST_LABEL: LabelMap = {
  OK: "正常",
  STALE: "数据陈旧",
  UNAVAILABLE: "数据不可用",
};

/** 窗口内的持仓动作（`constraints.position_action`）。 */
export const POSITION_ACTION_LABEL: LabelMap = {
  none: "不动持仓",
  tighten: "收紧止损",
  reduce: "按比例减仓",
};

/** NewsIntel 确认数据的指标键（`ni_confirm_metrics.metric_key`）。 */
export const CONFIRM_METRIC_LABEL: LabelMap = {
  btc_spot_etf_net_flow: "BTC 现货 ETF 净流入",
  fedwatch_probe: "CME FedWatch 探测",
};

/** 确认数据 value 里的字段名。 */
export const CONFIRM_FIELD_LABEL: LabelMap = {
  net_flow: "净流入",
  unit: "单位",
  reachable: "接口可达",
  cut_prob: "降息概率",
  hike_prob: "加息概率",
  hold_prob: "不变概率",
};

/** 确认数据的计量单位。 */
export const CONFIRM_UNIT_LABEL: LabelMap = {
  unknown_scrape: "来源页面未标注",
  usd_million: "百万美元",
};

/** 确认数据来源。 */
export const CONFIRM_SOURCE_LABEL: LabelMap = {
  farside: "Farside（ETF 流向）",
  fedwatch: "CME FedWatch",
  template: "内置模板",
};

/** NewsIntel 数据源（`ni_source_health.source`）。 */
export const NEWS_SOURCE_LABEL: LabelMap = {
  template: "内置日历模板",
  csv_import: "CSV 导入",
  fed_fomc: "Fed FOMC 日历",
  fed_rss: "Fed 货币政策 RSS",
  farside: "Farside ETF 流向",
  fedwatch: "CME FedWatch",
};

/** 数据源健康状态：连续失败 ≥3 次为 UNAVAILABLE，否则记 STALE。 */
export const NEWS_SOURCE_STATE_LABEL: LabelMap = {
  OK: "正常",
  STALE: "偶发失败",
  UNAVAILABLE: "不可用",
};
