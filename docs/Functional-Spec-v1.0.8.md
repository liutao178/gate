# Gate AI Trader · 现有功能说明书（基于 v1.0.8 代码实况）

**编写日期**：2026-12-06
**依据**：`backend/app`、`frontend/src` 当前源码逐文件核对（不是 PRD 复述）。
**用途**：盘点系统"现在实际能做什么"，并在第 21 章列出"缺什么、哪些只是写在配置里却没生效"，供决定后续补充项。

> **与 PRD 的关系**：`Gate-v1.0.8.md` 是"要做什么"，本文是"已经做了什么、做到什么程度"。两者不一致处以本文（代码事实）为准，不一致本身就是第 21 章的内容。

### 状态图例

| 标记 | 含义 |
| --- | --- |
| ✅ | 已实现，代码路径完整 |
| ⚠️ | 部分实现 / 有前提条件 / 行为与直觉不同 |
| ❌ | 未实现 |
| 💤 | 参数/字段已存在（库、API、界面），但代码中没有任何地方使用 |

---

## 目录

1. 系统概述
2. 运行模式与全局开关
3. 启动流程与就绪判定
4. 行情模块（MarketFeed）
5. 策略模块
6. AI 研判模块
7. 风控模块（RiskGuard）
8. 下单与保护链路（TradingOrchestrator）
9. 本地止损监控（StopMonitor）
10. 对账与私有 WS（Reconciler / PrivateFeed）
11. Gate 客户端（GateClient）
12. 时间同步（TimeSync）
13. 消息面模块（NewsIntel）
14. 回测模块
15. 告警与通知
16. 可观测性与运维
17. REST API 清单
18. 前端页面功能
19. 数据模型
20. 配置参数清单
21. **缺口与待补充清单**（重点）
22. 测试覆盖现状

---

## 1. 系统概述

### 1.1 定位

本机单用户、免登录的 Gate.io **USDT 永续合约**智能体量化交易系统。核心链路：

```
行情 → 技术指标/策略信号 → (AI 研判) → 硬风控 → 意图落库 → Gate 下单 → 保护单/本地止损 → 对账
                                   ↑
                          消息面事件窗（只做"禁开/撤单/减仓/收紧"，不产生方向）
```

**设计第一优先级**：任何单点故障不得造成不可控亏损（先写意图、启动对账、无保护窗口限时、双通道止损、事件窗禁开）。

### 1.2 运行形态

| 项 | 实况 |
| --- | --- |
| 后端 | Python 3.11+ / FastAPI / SQLAlchemy(async) / SQLite(WAL) / httpx / gate-ws / openai SDK / pandas+numpy |
| 前端 | React + Vite + TypeScript + Ant Design + lightweight-charts |
| 进程 | 单进程多 asyncio 任务（无 MCP、无外部队列） |
| 访问 | 仅绑定 `127.0.0.1:8000`（`bind_host` 非本机直接拒绝启动）；前端 `127.0.0.1:5173`；CORS 白名单仅这两个源 |
| 认证 | 无登录。唯一例外：NewsIntel 手动推入需本机 token，Webhook 需 HMAC |
| 单实例 | `%LOCALAPPDATA%\gate-ai-trader\instance.lock` 文件锁，重复启动直接退出 |
| 进程守护 | `watchdog.ps1`（计划任务每分钟）读 `watchdog.heartbeat`，超过 60s 未更新则杀进程并重启 |
| 启动脚本 | `start-backend.ps1` / `start-frontend.ps1` |

### 1.3 后台常驻任务

| 任务 | 周期 | 职责 |
| --- | --- | --- |
| `market_feed` | 0.5s | 行情采集、K 线聚合、策略评估、产生信号事件 |
| `gate-ws-feed` | 常驻 | Gate 公有 WS（ticker + candlesticks） |
| `private_feed` | 常驻 | Gate 私有 WS（orders/positions/usertrades）→ 触发事件对账 |
| `stop_monitor` | 0.2s + 1s | 本地止损判定（WS 价 + REST 价，取最保守） |
| `trading_orchestrator` | 事件驱动 | 消费事件队列，AI→风控→下单 |
| `reconcile` | 30–300s（默认 60s） | 周期对账、超时撤限价单、同步权益 |
| `watchdog_hb` | 15s | 写心跳文件、检查 NewsIntel Runtime、必要时重同步时钟 |
| `news_intel_runtime` | 5s | 日历→窗口、COOLDOWN、lease、确认数据、归档 |
| `notifier_daily` | 每日 08:00 | 发送日报告警 |
| `gate write worker` | 队列 | 串行下单/撤单，限速 + 429 退避 |

---

## 2. 运行模式与全局开关

### 2.1 执行模式 `execution_mode`

| 模式 | 行为 | 交易所写入 |
| --- | --- | --- |
| `DRY_RUN`（默认） | 本地模拟成交（即时 FILLED）、本地持仓；对账恒通过 | ❌ 不写 |
| `TESTNET` | 签名调用 Gate 测试网 | ✅ |
| `LIVE` | 签名调用 Gate 实盘 | ✅ |

### 2.2 切换约束（`PUT /api/settings`）

- ✅ `TESTNET` / `LIVE` 保存时**自动强制** `mock_market=false`（不再因 mock 仍开着而 400；前端开关同步禁用）。
- ✅ 切 `LIVE` 必须传 `confirm_live="CONFIRM LIVE"`，并立即做一次签名健康检查（含时钟偏移、合约账户只读），不通过则回滚模式。
- ✅ 切 `TESTNET` 同样做健康检查，不通过则回滚。
- ✅ `GRID_DYNAMIC` 策略在 LIVE 下**禁止创建与启动**。
- ✅ 切 LIVE 写一条审计 `CONFIRM_LIVE`。
- ✅ 写入限流下限：下单间隔 ≥10ms（≤100 r/s）、撤单间隔 ≥5ms（≤200 r/s）。
- ✅ 切换 `ai_provider` 时自动带出对应 `base_url` / `model` 预设（openai / deepseek）。

### 2.3 行情源 `mock_market`

| 值 | 行情 | 私有 WS |
| --- | --- | --- |
| `true` | 内置随机游走模拟（BTC 95000 / ETH 3500 / SOL 180） | 关闭 |
| `false` | Gate WS，断线 >30s 降级 REST | 开启（需 key） |

### 2.4 一键急停 Kill Switch

`POST /api/trading/kill-switch {enabled}`；前端右上角红色按钮（带二次确认）。

启用时实际执行：

1. ✅ 持久化 `kill_switch=true`（重启后仍生效）。
2. ✅ 所有 `RUNNING` 策略置 `PAUSED`。
3. ✅ 对非 DRY_RUN：先 `list_open_orders` 并**真实撤销交易所上的系统开仓单**（`text` 以 `t-` 开头且非 reduce-only；手动单/保护单/条件单不动），再把本地对应订单标 `CANCELED`（`cancel_reason=KILL_SWITCH`）；撤单失败的订单标 `UNKNOWN` 并 P0 告警；查询交易所失败则本地状态不改、P0 告警。接口返回 `cancel` 汇总（G-07 已处理，**待 Testnet 实测**）。
4. ✅ 清空事件队列里的信号事件，保留 `STOP/CLOSE/KILL` 类事件（止损不受影响）。
5. ✅ 写审计。
6. ✅ 不平已有仓位（本地止损与交易所保护单继续生效）。
7. ✅ 风控与就绪判定中 Kill Switch 优先级最高（开仓与平仓路径都先判它）。

解除：同一接口 `enabled=false`；解除后**不会自动恢复策略**（保持 PAUSED），需手动启停；`trading_ready` 由下一次周期对账重新置位。

---

## 3. 启动流程与就绪判定

### 3.1 启动顺序（`main.py lifespan`）

```
1. bind_host 校验（非 127.0.0.1/localhost 退出）
2. 实例文件锁
3. Gate 字段映射自检 self_check()
4. init_db（建表 + 轻量列迁移）
5. boot_stage=BOOTING；TimeSync 校准（非 DRY_RUN 时对 Gate 服务器时间）
   └─ 偏移 >30s 且非 DRY_RUN → boot_stage=CLOCK_SKEW，进程退出
6. Gate 健康检查（签名）→ boot_stage=MARKET_DATA_WARM
7. 启动：Notifier → MarketFeed → PrivateFeed → StopMonitor → Orchestrator → NewsIntelRuntime
8. 启动对账 Reconciler.run(BOOT)
9. 判定 READY：
     DRY_RUN                → 直接 READY
     非 DRY_RUN 且（签名OK 且 对账OK）→ READY
     否则                    → GATE_UNVERIFIED / RECONCILE_REQUIRED，禁止开仓，并发 P0 告警
```

### 3.2 `boot_stage` 取值

`BOOTING → STATE_RESTORED → MARKET_DATA_WARM → READY`；异常分支：`CLOCK_SKEW`、`GATE_UNVERIFIED`、`RECONCILE_REQUIRED`。

### 3.3 `/health/ready` 的 `trading_ready`

同时满足才为 true：总线 ready ∧ 未急停 ∧ `boot_stage=READY` ∧ 对账 OK ∧（DRY_RUN 或 Gate 状态 `VERIFIED`）。接口还返回：Gate 状态/权限、时钟同步快照、对账摘要、429 次数、各通道心跳、AI 预算/熔断、NewsIntel 状态摘要。

---

## 4. 行情模块（MarketFeed）

### 4.1 数据源

| 来源 | 触发条件 | `market_source` |
| --- | --- | --- |
| Mock 随机游走 | `mock_market=true` | `mock` |
| Gate 公有 WS（ticker + 15m/5m/1h K 线订阅） | `mock_market=false` | `gate-ws` |
| REST 降级 | WS 静默 >30s | `gate-rest` |
| 过期标记 | 价格时间戳超过 `max_market_data_age_ms`（默认 3000ms） | `gate-ws-stale` / `gate-rest-stale` |

- 订阅币种：`allowed_symbols_json`（默认 BTC/ETH/SOL_USDT），最多取前 8 个；`DEFAULT_SYMBOLS` 会被强制并入。
- 周期：本地聚合 `5m/15m/1h/4h`；WS 另订阅 15m/5m/1h 的 K 线通道（4h 仅靠 ticker 聚合）。
- K 线缓存：内存 `deque(maxlen=500)` / 每个 `symbol:timeframe`。

### 4.2 行情过期保护

- ✅ 行情过期 → `bus.open_blocked_stale_market=true`，**只禁新开仓**，止损与平仓路径继续工作。
- ✅ WS 断线 >30s → P1 告警 `WS_DISCONNECT`，降级 REST。
- ⚠️ REST 降级分支（`_tick_rest`）实际**不拉取行情**，只是复用 `bus.latest_prices` 中的最后价格并继续聚合 K 线，因此降级后价格不会更新、很快会被判过期（见 §21 G-12）。

### 4.3 信号触发逻辑

`_evaluate_strategies`（每 0.5s 轮询所有 `RUNNING` 且未归档的策略）：

1. K 线条数 `<40` 跳过。
2. 触发条件：当前时刻处于周期边界后 2 秒内；**否则以 2% 概率抽样评估**（所以信号并不严格"每根 K 线一次"）。
3. 信号 LONG/SHORT 才入队事件，去重键 `strategy:symbol:tf:最后K线ts:方向`，去重窗口仅 1 秒。
4. 事件队列容量 1000；队列满时，`STOP/CLOSE/KILL` 事件可挤掉最旧的普通事件，其余事件丢弃。

---

## 5. 策略模块

### 5.1 策略类型

| 类型 | 信号规则 | 可配参数（`params_json`） | 备注 |
| --- | --- | --- | --- |
| `EMA_PULLBACK` EMA 趋势回调 | 快线>慢线 且 \|close−快线\|≤`pullback_atr_tol`×ATR 且 close≥快线 → LONG；镜像为 SHORT | `ema_fast`=20、`ema_slow`=50、`atr_period`=14、`pullback_atr_tol`=0.5、`sl_atr_mult`=1.5、`tp_atr_mult`=2.5 | 前端参数页只暴露此类参数 |
| `RSI_REVERSAL` RSI 反转 | RSI≤`rsi_oversold` 且 close≤布林下轨 → LONG；RSI≥`rsi_overbought` 且 close≥上轨 → SHORT | `rsi_period`=14、`rsi_oversold`=30、`rsi_overbought`=70、`boll_period`=20（σ 固定 2） | |
| `GRID_DYNAMIC` 动态网格 | close≤下界 → LONG；≥上界 → SHORT；close<中轴×0.995 → LONG | `grid_lower` / `grid_upper`（缺省取布林下/上轨） | ⚠️ 本质是区间信号，不是多层网格挂单；**LIVE 禁用** |
| `CUSTOM_RULE` 自定义规则 | `rules` 逐条比较，`combine` 取 AND/OR，命中则输出 `direction` | `rules:[{indicator, op(> < ==), threshold}]`、`combine`、`direction` | 前端没有规则编辑器（见 §21） |

可用于自定义规则的指标：`close, ema_fast, ema_slow, atr, rsi, volume, volume_ma, boll_lower/mid/upper`。

- ✅ 现货（`market_type=spot`）的 SHORT 信号被置为 NONE。
- ⚠️ 但下单链路只有合约接口，现货策略并没有对应的现货下单通路（见 §21 G-13）。

### 5.2 指标（`indicators.py`）

EMA（`ewm span`）、ATR（TR 简单滚动均值）、RSI（简单滚动均值版，非 Wilder）、布林带、`volume_ma(20)`、最近 5 根收益率。少于 30 根返回 `not_ready`。

### 5.3 策略通用字段

名称、类型、市场（futures/spot）、交易对、周期（5m/15m/1h/4h）、是否启用 AI 过滤、AI 最小间隔、自定义 Prompt（≤2000 字）、单笔风险占比（`risk_per_trade_pct`，默认 1%）、目标杠杆、止损/止盈触发价类型（LAST/MARK/INDEX）、保护单过期秒数（默认 7 天）、`version`、归档标记、累计交易数/胜数/已实现盈亏。

### 5.4 生命周期与操作

| 操作 | 实况 |
| --- | --- |
| 创建 | 默认 `PAUSED`；GRID 在 LIVE 下拒绝 |
| 编辑 | ✅ 必须先暂停（RUNNING 返回 409）；编辑后 `version+1` |
| 启停 toggle | ✅ GRID 在 LIVE 下不可启动 |
| 归档（删除） | ✅ 软删除：`archived=true` 且置 PAUSED |
| 试运行 run-once | ✅ 入队 `MANUAL_TEST` 事件，**永不真实下单**（只分析 + 审计）；前端轮询 `strategy_runs` 状态 |
| 回测 | 见 §14 |
| 指标 | ✅ 列出最近 20 条 `strategy_metrics`；列表页展示最新一条 PF/回撤/样本数 |

> ✅ 已实现盈亏现由 `core/position_closer.finalize_close` 统一回写（价差×数量×合约乘数 − 平仓手续费），写入 `TradeOrder/Position/Strategy.realized_pnl`，全平且累计盈利时 `win_trades += 1`；DRY_RUN 下同步更新模拟权益（G-01 已处理）。`total_trades` 仍仅在"下单成功"时 +1。

---

## 6. AI 研判模块

### 6.1 角色与边界

- AI **只做"是否放行 + 止损/止盈 ATR 倍数微调"**，系统提示词明确禁止给出数量、杠杆、方向。
- 输入：指标快照、当前持仓概览（symbol/side/qty）、资金费率、策略自定义 Prompt。
- 输出 Schema：`approve`、`confidence(0–1)`、`adjusted_sl_atr`、`adjusted_tp_atr`、`reasoning`；强制夹紧 SL∈[1.0,2.5]、TP∈[1.5,6.0]。

### 6.2 供应商

| 供应商 | Base URL | 默认模型 |
| --- | --- | --- |
| openai | `https://api.openai.com/v1` | `gpt-4o-mini` |
| deepseek | `https://api.deepseek.com/v1` | `deepseek-reasoner` |

- ✅ "测试 AI 连通性"按钮（`/api/settings/test-openai`）。
- ⚠️ `response_format=json_object` 对 `deepseek-reasoner` 的兼容性未验证。
- ⚠️ 费用估算是固定单价 `(token数)×0.0000002`，与供应商/模型无关。

### 6.3 预算与熔断

| 机制 | 实况 |
| --- | --- |
| 日预算（调用数 / Token / 费用） | ✅ 超限 → `AI_BUDGET_EXHAUSTED`，该次信号写审计并丢弃；按 UTC 日自动重置 |
| 最小间隔 | ✅ `max(全局, 策略)` 秒，同 symbol 节流；`MANUAL_TEST` 不受限 |
| 并发上限 | ✅ `ai_max_concurrency`（超限直接丢弃该事件） |
| 超时 | ✅ `ai_timeout_ms`（默认 8000） |
| 熔断 | ✅ 连续失败 3 次 → 熔断 5 分钟，P2 告警；熔断期间视为 AI 不可用 |
| 每分钟调用上限 | 💤 `ai_max_calls_per_minute` 无代码使用 |

### 6.4 无 Key / 失败时的行为

| 场景 | DRY_RUN | TESTNET / LIVE |
| --- | --- | --- |
| 无 API Key | 返回"模拟研判"（approve=true，confidence 0.55） | `AI_UNAVAILABLE` → 拒绝开仓 |
| 调用失败 + `ai_failure_policy=LOCAL_RULES` | 本地规则（RSI<70 放行） | ⚠️ 仍然拒绝（本地规则仅在 `allow_mock`=DRY_RUN 时生效） |
| 调用失败 + `BLOCK_OPEN`（默认） | 拒绝 | 拒绝 |

---

## 7. 风控模块（RiskGuard）

### 7.1 双路径

| 路径 | 检查 | 使用者 |
| --- | --- | --- |
| 开仓 `evaluate_open` | 完整顺序（下表） | 策略信号下单 |
| 平仓 `evaluate_close` | 仅检查 Kill Switch | ⚠️ **已定义但没有任何调用方**；实际平仓/止损/减仓/收紧是各自代码路径，天然不经过 News 约束（行为满足，结构未拆） |

### 7.2 开仓检查顺序与拒绝码

| # | 检查 | 拒绝码 |
| --- | --- | --- |
| 1 | 急停 | `KILL_SWITCH` |
| 2 | 对账未通过（非 DRY_RUN） | `RECONCILE_REQUIRED` |
| 3 | 行情过期 | `MARKET_STALE` |
| 4 | **NewsIntel 约束**（纯内存读取）：窗口/COOLDOWN 禁开、lease 过期、恢复失败锁、数据不可信+fail_closed、桥接异常 | `NEWS_WINDOW_BLOCK` / `NEWS_LEASE_EXPIRED` / `NEWS_RECOVERY_FAIL_CLOSED` / `NEWS_TRUST_FAIL_CLOSED` / `NEWS_BRIDGE_ERROR` |
| 5 | 杠杆超过窗口杠杆帽（B 级） | `NEWS_LEVERAGE_CAP` |
| 6 | 幂等：`client_order_id` 在意图/订单表已存在 | `DUPLICATE_INTENT` |
| 7 | 交易对不在白名单 | `SYMBOL_NOT_ALLOWED` |
| 8 | 持仓模式为 `dual_plus` | `DUAL_PLUS_FORBIDDEN` |
| 9 | 目标杠杆 > `max_leverage` | `EXPOSURE_EXCEEDED` |
| 10 | 入场价非法 / 偏离标记价 > `max_price_deviation_pct`(1%) | `PRICE_INVALID` |
| 11 | \|资金费率\| > `funding_rate_max`(0.1%) | `FUNDING_TOO_HIGH` |
| 12 | 当前持仓数 ≥ `max_open_positions`；今日订单数 ≥ `max_orders_per_day` | `EXPOSURE_EXCEEDED` |
| 13 | 同 symbol 距上次下单 < `cooldown_seconds`(900s) | `COOLDOWN` |
| 14 | 止损缺失/方向错误/距离不在 [0.3%, 5%] | `STOP_INVALID` |
| 15 | 日亏损 ≤ −(权益×`daily_loss_limit_pct`) 或 ≤ −`daily_max_loss_usdt`；单策略日亏 ≤ −(权益×`strategy_daily_loss_pct`) | `DAILY_LOSS_LIMIT` |
| 16 | 同策略最近 N 笔（`consecutive_loss_pause_count`=4）全亏且未满 `consecutive_loss_pause_hours`(4h) | `COOLDOWN` |
| 17 | AI 熔断 / 预算耗尽 | `AI_BUDGET_EXHAUSTED` |
| 18 | 仓位反算后不足最小量 / 名义价值超 `max_position_notional_pct`(25%) / 低于 `min_notional_usdt`(5) | `EXPOSURE_EXCEEDED` / `PRICE_INVALID` |

> ✅ #15、#16 依赖的 `TradeOrder.realized_pnl` 现已写入，日亏/连亏熔断可触发；"今日"边界按 `trading_day_timezone` 切日（G-01/G-18 已处理）。新增红线见 §20.1。

### 7.3 仓位反算

```
risk_budget = 权益 × risk_per_trade_pct
raw_qty     = risk_budget / (|入场价 − 止损价| × 合约乘数)
qty         = floor(raw_qty / qty_step) × qty_step
名义价值    = qty × 入场价 × 合约乘数
若 名义价值 > 权益 × max_exposure_multiple(3) → 按上限缩量
若 名义价值 > 权益 × max_position_notional_pct → 拒绝
```

### 7.4 止损/止盈价来源

`止损 = 入场 ∓ sl_mult×ATR`，`止盈 = 入场 ± tp_mult×ATR`；倍数默认取策略 `params_json`（1.5/2.5），若开启 AI 则用 AI 夹紧后的倍数。

---

## 8. 下单与保护链路（TradingOrchestrator）

### 8.1 单个信号的完整处理（`_handle_event`）

```
取策略 → (K线/指标) → 信号 NONE? → 审计 NO_SIGNAL
→ [AI 预算 → 节流 → 并发 → 资金费率 → AI 判定]
→ Testnet/Live 且 mock_market? → TRADE_REJECTED_MOCK_MARKET
→ AI 拒绝? → AI_REJECTED
→ 算止损止盈 → 取合约元数据（持仓模式/乘数/步长）→ dual_plus? → POSITION_MODE_UNSUPPORTED
→ RiskGuard.evaluate_open → 拒绝? → RISK_REJECTED（审计）
→ MANUAL_TEST? → 仅分析，OK_ANALYSIS_ONLY
→ 设置杠杆（失败 → LEVERAGE_SET_FAILED）
→ 意图落库 OrderIntent(PENDING→SENT)  ← 先写后发
→ 创建 TradeOrder(SUBMITTING)
→ 注册本地硬止损（临时）+ 启动"无保护窗口"看门狗
→ GateClient.place_order（LIMIT/GTC）
→ 结果处理（见 8.3）→ 审计 ORDER_PLACED
```

- ✅ 每个 symbol 串行（`symbol_locks`）。
- ✅ 所有分支均写 `audit_logs`（含 AI 来源/供应商/模型/token/费用/风控原因/最终动作/指标快照）。
- ✅ 编排器内部异常也落审计 `ORCH_ERROR:<异常类型>`。

### 8.2 订单形态

| 项 | 实况 |
| --- | --- |
| 开仓单类型 | **仅限价单 LIMIT / GTC**，价格取最新收盘价 |
| 市价单 | 仅用于：本地止损触发、手动平仓、无保护超时平仓、NewsIntel 减仓（均为 reduce-only IOC） |
| 持仓模式 | 仅支持单向 `single`；`dual_plus` 被拒 |
| 订单号 | `t-gat-…`(开仓) / `t-fst-…`(本地止损) / `t-man-…`(手动平仓) / `t-up-…`(无保护超时) / `t-rsl-…`(补挂止损) |

### 8.3 下单后的保护

**Testnet/Live（`_live_place_order`）**：开仓单成功后**立即**追加挂两张条件单（reduce-only、`auto_size`、`price_type` 取策略配置）：

- 止损条件单（LONG rule=2 / SHORT rule=1），若挂失败 → 立即尝试 reduce-only 市价平掉并返回 `PROTECTION_FAILED`。
- 止盈条件单（失败只忽略，不影响持仓）。
- ✅ `Position.protection_order_id`（止损）与 `Position.take_profit_order_id`（止盈）分别入库；ack 路径把两张 id 存入 `TradeOrder.protection_json`，供对账接管时复用（G-04/G-05 已处理）。

**无保护窗口看门狗**：开仓提交时即启动 `max_unprotected_ms`（默认 3000，界面可调 500–3000）计时；到期若对应持仓仍无 `protection_order_id` → P0 告警 `UNPROTECTED_TIMEOUT` + 市价 reduce-only 平仓；平仓失败则持仓置 `RECONCILIATION_REQUIRED`。

**临时本地硬止损**：下单前就以"止损价"在 `bus.hard_stops` 注册，不等交易所确认；成交后用真实 `position_id` 替换。

### 8.4 成交结果处理

| 结果 | 处理 |
| --- | --- |
| 即时成交（或 DRY_RUN） | 订单 `FILLED` + `TradeFill` + 创建 `Position(OPEN)` + `PositionStop(ACTIVE)` + 注册硬止损 + 立刻事件对账 |
| 已挂单未成交（ACKNOWLEDGED） | 订单置 `ACKNOWLEDGED`，启动超时撤单任务（`open_limit_timeout_seconds`，默认 15s）；**此时不创建 Position** |
| 失败/拒绝 | 订单 `REJECTED`/`UNKNOWN`，意图 `FAILED`/`UNKNOWN`，移除临时硬止损；`UNKNOWN` 意图会让下一次对账失败并**阻断后续开仓** |

超时撤单有两处：开仓任务自带一个；周期对账循环（`reconcile`）也会扫描所有超时的 LIMIT 单并撤销。

### 8.5 订单状态

`CREATED / SUBMITTING / ACKNOWLEDGED / PARTIALLY_FILLED / FILLED / CANCELED(CANCELLED) / REJECTED / UNKNOWN`。
> ⚠️ 取消状态拼写在代码中既有 `CANCELED` 又有 `CANCELLED`（NewsIntel 撤单用后者），统计/筛选时容易漏（见 §21 G-15）。

### 8.6 意图状态

`PENDING → SENT → ACKED → FILLED`；异常：`FAILED / UNKNOWN / CANCELED`。重启/对账时，非终态意图会与交易所挂单比对：匹配则置 `ACKED`，不匹配且已发送过则置 `UNKNOWN` 并阻断开仓。

---

## 9. 本地止损监控（StopMonitor）

- ✅ **双通道**：通道 A = 总线上的 WS 标记价/最新价；通道 B = 每 1s REST 轮询（DRY_RUN/mock 时用总线价代替）。判定取**最保守价**（LONG 取三者最小，SHORT 取最大）。
- ✅ 命中后置 `one_shot` 并发 `STOP` 事件（去重键含 position_id/止损价/版本），由编排器 `_handle_fast_stop` 处理：持仓置 `CLOSING` → reduce-only 市价 IOC 平仓 → 成功置 `CLOSED` 并移除硬止损；失败置 `RECONCILIATION_REQUIRED`；写审计 `LOCAL_STOP_TRIGGERED`。
- ✅ 每个持仓平仓用 `close_intent_locks` 互斥，防止与手动平仓冲突。
- ✅ 行情过期只禁开仓，不影响止损监控。
- ✅ 本地监控已支持**止损与止盈**（保守价：多头取最低价源、空头取最高价源，所有价源一致才触发止盈；`HardStop.take_profit`）。触发后经 `close_position_market` 市价 reduce-only 平仓，DRY_RUN 下止盈也会被模拟触发（G-03 已处理）。反向信号平仓为**可选**：策略参数 `exit_on_reverse_signal=true`（默认 false，回测同样默认关闭，口径一致）。
- ✅ 平仓成功后回写已实现盈亏，并撤销交易所上残留的止损/止盈条件单（撤销失败发 P1 `RESIDUAL_PROTECTION_ORDER`）（G-01/G-04 已处理）。

---

## 10. 对账与私有 WS

### 10.1 对账触发

| 触发 | 来源 |
| --- | --- |
| `BOOT` | 启动阶段，未通过则不 READY |
| `EVENT` | 私有 WS 的 orders/positions/usertrades 回调（同 symbol 1s 去抖）；成交后立即触发 |
| `PERIODIC` | 每 60s（可配 30–300s） |

### 10.2 对账内容（非 DRY_RUN）

1. **意图**：非终态意图匹配交易所挂单 → `ACKED`；否则 `UNKNOWN`（阻断开仓 `BLOCK_OPEN_UNKNOWN_INTENT`）。
2. **本地有仓、交易所无仓** → `RECONCILIATION_REQUIRED` + **策略置 PAUSED** + P0 `RECONCILE_DRIFT`。
3. **数量不一致** → 以交易所为准修正本地数量，`stop_version+1`。
4. **有仓无保护单** → 自动补挂止损条件单（`MISSING_STOP` P0 告警）；补挂失败 → `RECONCILIATION_REQUIRED`。
5. **交易所有仓、本地无记录** → P0 `ORPHAN_POSITION`（仅告警，不接管）。
6. 同步 `hard_stops`（本地止损注册表）与 `PositionStop`。
7. 结果写 `reconciliation_runs`；`drift==0` 且无未知意图才 `ok=true`。

DRY_RUN：恒 ok，只把本地持仓的止损同步进 `hard_stops`。

### 10.3 `auto_flatten_on_drift`

✅ `auto_flatten_on_drift=true` 时，对**无法匹配系统订单的孤儿仓位**自动市价 reduce-only 平仓（记 `AUTO_FLATTEN` 订单并按开仓均价/当前价估算 PnL）；"本地有仓交易所无仓"无仓可平，仍只告警（G-08 已处理）。

### 10.4 私有 WS

订阅 `!all` 的订单/仓位/成交；任何回调只触发**事件对账**，不直接落成交、不更新订单状态。DRY_RUN/mock 时关闭；无 key 显示 `NO_CREDENTIALS`；断线 P1 告警并重连，状态 `DEGRADED` 时对账循环缩短为 5s。

---

## 11. Gate 客户端（GateClient）

| 能力 | 实况 |
| --- | --- |
| 签名 | Gate APIv4 HMAC-SHA512 签名（`gate_auth.py`） |
| 写队列 | 优先级队列单 worker 串行；保护性/平仓优先（`protective_order_priority`），开仓次之 |
| 限速 | 下单最小间隔（默认 20ms）、撤单最小间隔（默认 10ms） |
| 429 | 指数退避重试（默认基准 200ms，最多 3 次）；近 60s 429 次数入总线并展示 |
| DRY_RUN | 本地模拟：开仓立即 FILLED 并记入模拟持仓；平仓/撤单直接成功 |
| 价格/数量预校验 | 数量>0、价格有限、偏离标记价≤`max_price_deviation_pct`、名义价值≥`min_notional_usdt`（reduce-only 豁免） |
| 价格类型映射 | LAST/MARK/INDEX → Gate 枚举，映射失败直接抛错 |
| 读接口 | 账户余额、持仓、挂单、资金费率（带缓存）、合约元数据（乘数/步长/最小量/持仓模式） |
| 写接口 | 设杠杆、下单、条件单（止损/止盈，`auto_size`）、市价平仓、撤单、撤条件单 |
| 防呆 | Testnet/Live 且 `mock_market=true` 的任何写入都被拒（`TRADE_REJECTED_MOCK_MARKET`） |
| 健康检查 | 时钟偏移（>30s 判失败）→ 公共合约 → 签名读合约账户 → `VERIFIED`；返回权限自检（建议关提现/绑 IP 的提示） |
| 功能禁用 | 禁用项通过 `reject_forbidden` 抛 `FeatureDisabledError` |
| 仅合约 | 所有交易接口为 `/futures/usdt/*`，无现货接口 |

### 11.1 条件单 `auto_size` 核对（Testnet 上线前人工）

- `GET /api/trading/auto-size-checklist`：6 项核对清单（rule 语义、`auto_size` 取值、reduceOnly 接受、expiration 单位、止盈止损并存、Testnet/Live 差异），默认全部 `UNVERIFIED`。
- `POST /api/trading/auto-size-probe`：生成 payload 预览；`dry_run_only=false` 且 TESTNET 时可真实下一张探测条件单；LIVE 一律拒绝。
- ⚠️ 核对状态只存在于请求参数里（`checklist_overrides`），**不持久化，也不作为 LIVE 的放行门槛**（见 §21 G-16）。

---

## 12. 时间同步（TimeSync）

- ✅ 以 Gate 服务器时间（`/spot/time` 等）计算偏移 `offset_ms = 本地 − 服务器`，每小时由 watchdog 触发刷新。
- ✅ 三级：`NORMAL`(<5s) / `MONOTONIC`(5–30s) / `CRITICAL`(>30s)。
- ✅ `MONOTONIC` 档：用"最近校准点 + 单调时钟"推算当前时间，防止墙钟跳变影响 NewsIntel 窗口边界；P2 告警。
- ✅ `CRITICAL` 档：非 DRY_RUN 启动直接退出；运行中 NewsIntel 发 P0。
- ✅ `TimeSync.now()` 返回**交易所对齐的 naive UTC**，NewsIntel 全部窗口判断都用它。

---

## 13. 消息面模块（NewsIntel）

**定位**：只提供"环境态与防守约束"，**从不生成开仓方向**，也**不影响平仓/止损**（开仓路径单向读取）。

### 13.1 总体结构

```
CalendarSync(模板/CSV/手动) ─┐
快讯入口(手动推入/Webhook) ──┼→ 事件窗口管理 EventWindowManager ─→ 约束合并 ─→ SharedBus.news_intel ─→ RiskGuard(开仓)
确认数据(ETF/FedWatch) ──────┘        │                                   ↑
                                      └→ 撤单 / reduce / tighten / 告警 / 审计
Runtime：tick 5s、lease 续约、数据可信度、每日归档、watchdog 自愈
```

### 13.2 事件日历

| 来源 | 说明 |
| --- | --- |
| 内置模板 | FOMC（下一个周三 19:00 UTC，含决议+发布会双锚点）、NFP（下月首个周五 13:30 UTC）、CPI（每月 15 日 13:30 UTC）。⚠️ 都是**近似占位**，标 `reference_only=true`，需用 CSV 校准 |
| CSV 导入 | `POST /api/news/calendar/import`。必填 `timezone`（IANA）；缺列、非法时区、缺标题/时间 → **整批拒绝**并返回行号原因；统一转 UTC 存储；支持 `decision_at/press_at/symbols(用|分隔)/scope/severity/category/forecast/previous/actual/source_url/external_id`；以 (source, external_id) 做 upsert |
| 手动创建 | `POST /api/news/events`（等级 A/B/C、scope、symbols、分类）；`SYMBOL/SYMBOL_SET` 必填 symbols；⚠️ 时区固定写 `UTC`；创建后立即 tick |
| 周汇总 | `GET /api/news/week-summary` 未来 7 天 A/B 级事件 |
| 日历查询 | `GET /api/news/calendar?days=&severity=`（默认 14 天，最多 60） |

分类：`FED / MACRO_DATA / GEO_ENERGY / GOLD_FLOW / CRYPTO_NATIVE / TECH_SWAN`。Scope：`ALL / SYMBOL / SYMBOL_SET`（`ALL` 仅覆盖交易白名单内 symbol）。

### 13.3 事件窗口（A/B 级）

窗口边界：

- 普通事件：`[scheduled − a_window_before(30m), scheduled + a_window_after(60m)]`。
- FED 且有 `decision_at`：`[decision − before, (press_at 或 decision) + after]`；缺 `press_at` 则退化为以 decision 计。

状态机：`SCHEDULED → IN_WINDOW → CLOSED`（COOLDOWN 窗口 `COOLDOWN → CLOSED`）。

| 规则 | A 级窗 | B 级窗 | COOLDOWN-A | COOLDOWN-B |
| --- | --- | --- | --- | --- |
| 禁止新开仓 | ✅ | ❌ | ✅ | ❌ |
| 杠杆上限 | — | `b_max_leverage`(3) | — | 同 B |
| 撤系统开仓单 | ✅（`cancel_open_orders`） | ❌ | ✅ | 可配 `cooldown_b_cancel`(默认关) |
| 存量仓动作 | `position_action`(none/reduce/tighten) | none | none | none |
| 滑点保护 | ✅（见下注） | ❌ | ❌ | ❌ |

> 注：A 窗的 `slippage_guard` 标志存在，但开仓单目前恒为限价单、且 A 窗本身已全部禁开，因此该标志实际**无增量作用**；`slippage_guard_before/after_sec` 两个参数 💤 未参与计算。

增强行为：

- ✅ **提前提醒**：窗口开始前 30/15/5 分钟 P1 告警 `calendar.pre_alert`。
- ✅ **时间修订检测**：日历事件时间变化 → 重算窗口并 P1 告警。
- ✅ **窗口合并**：相邻窗口间隔 ≤ `merge_gap_min`(15) 合并，记录 `merged_from`；COOLDOWN 不并入。
- ✅ **波动率延长出窗**（默认关）：窗口到点时若 ATR 仍 ≥ `vol_release_multiple`×进窗基线，则延长 `window_extend_min`，最多 `window_max_extensions` 次；重启后从快照恢复基线。
- ✅ **人工解除**：`POST /api/news/windows/{id}/release`（必填原因，写审计），解除后 30 秒内不会重新进入同窗（该守卫仅进程内存）。
- ✅ **窗口归档**：每日 03:00（`window_archive_hour`）归档已过期>1 小时的窗口，同时清理 10 分钟前的 nonce。

### 13.4 快讯与 COOLDOWN

入口：

- 本机手动推入 `POST /api/news/feed/manual`（见 13.9 安全）；前端"粘贴标题入库"。
- 外部 Webhook `POST /api/news/webhook/ingest`。

关键词分类（`taxonomy.classify_headline`，规则式）：

| 命中 | 等级 | 置信度 | 范围 |
| --- | --- | --- | --- |
| 被盗/hack/exploit/breach | A | high | 1 个币种→`SYMBOL`，多个→`SYMBOL_SET`，无→`ALL` |
| 上述 + 否认类词（否认/未发生/denies…） | C | high | 不触发 |
| 脱锚/depeg | A | high | ALL |
| SEC + 批准且无负面词 | C | medium | — |
| SEC + 驳回/起诉/罚款 | A | high | ALL |
| 量子/quantum | A | medium | ALL |
| 其它 | C | low | 不触发 |

币种识别只认 `BTC/ETH/SOL`。

COOLDOWN 开启流程（`open_cooldown_from_news`）：

1. 仅 A/B 级触发；时长 A=30m、B=15m。
2. `confidence < medium` → 只入库，标 `review_status=pending`，不触发。
3. 同一关键词 24h 内 A/B 命中 ≥ `cooldown_suppress_hits`(3) → 抑制并入复核队列，P1 告警。
4. 建 `NiWindowState(kind=COOLDOWN, window_id=cd-news-<id>)`，写审计 `NEWS_COOLDOWN_ENTER`，A 级 P0 / B 级 P1 告警（手动来源用 `news_intel.manual_cooldown`）。

### 13.5 约束合并引擎

多个窗口/COOLDOWN 同时有效时，风控只看合并结果（`phase` 仅展示）：`block`/`cancel`/`slippage` 取 OR；`max_leverage` 取最小；`position_action` 取最严（none < tighten < reduce）；lease 取最早过期。
⚠️ 合并是**全局一份**（`bus.news_intel`），symbols 取并集；某币种只要落在任一有效窗口的 symbols 内，就适用整份合并约束（偏保守，非逐币独立约束）。

### 13.6 订单归属分类与撤单

| 类别 | 判定 | 进窗处置 |
| --- | --- | --- |
| `SYSTEM_ENTRY` | 有意图记录，非 reduce-only，不在保护单表 | **撤**（最多重试 3 次，失败 P0 `UNPROTECTED_ORDERS`） |
| `SYSTEM_PROTECT` | reduce-only / `auto_size=close_*` / 命中 `position_stops` | **保留** |
| `FOREIGN` | 无意图记录 | 默认只告警（P1）；`foreign_order_policy=cancel` 才撤 |
| `UNKNOWN` | 无法判定 | **不撤** + 为该 symbol 持仓补本地硬止损（接管 2 小时，每 tick 复查）+ P0 |

指标：`unknown_order_ratio`、`foreign_order_total`、`takeover_total`、`cancels_total`、`cancel_fail_total`。分类结果写 `ni_order_class`。

### 13.7 存量仓动作（仅 A 级窗，默认 `none`）

- **reduce**：`target_qty = floor(持仓 × (1 − reduce_ratio))`（默认 0.3），reduce-only 市价；进度表 `ni_reduce_progress`，**目标量幂等**（部分成交后下次 tick 继续减），超 `reduce_retry_max`(5) → `REDUCE_STUCK` P0。
- **tighten**：只收紧不放松，目标止损 = `1.0×ATR(5m,14)` 收紧价；流程：先本地接管 → 撤旧保护单 → 立刻挂新保护单；3 秒内新单未确认 → 回滚并 P0；旧单撤失败则中止；回滚失败 → `RECONCILIATION_REQUIRED`；无 ATR 则跳过并告警。
- 前端：切到 reduce 或改 `reduce_ratio` 需弹窗确认。

### 13.8 lease、重启恢复与自愈

- ✅ lease（TTL 120s，心跳 30s/每 tick 续约）；**启动时先写 lease 再 Ready**；lease 过期 → 保持最后约束 + P0，不静默放行。
- ✅ 启动恢复：只加载 `end > now` 且未归档的窗口并幂等重放进窗处置；恢复失败 → 强制 `IN_WINDOW + scope=ALL` 禁开（`NEWS_RECOVERY_FAIL_CLOSED`），直到人工 release。
- ✅ Runtime watchdog：任务退出或 60s 无完成 tick → 后台重启（先 `_boot` 写 lease）；重启后 10 分钟仍未恢复 → P0 `news_intel.runtime_manual`。
- ✅ 数据可信度 `data_trust`：`OK`（日历源 <2×轮询周期）/ `STALE`（<6h，P1）/ `UNAVAILABLE`（≥6h 或无数据，P0）；`fail_closed=true` 且 `UNAVAILABLE` 且当前无窗口 → 禁开（`NEWS_TRUST_FAIL_CLOSED`）。
- ⚠️ 日历"新鲜度"目前只是内置模板的定时刷新（本地计算），**没有真正的外部日历数据源**，所以 `data_trust` 基本恒为 OK（见 §21 G-09）。

### 13.9 安全

| 入口 | 措施 |
| --- | --- |
| 手动推入 | `X-NewsIntel-Local-Token`（首次自动生成，存 `ni_settings`）+ Origin 须为 `127.0.0.1/localhost` + 10 次/分限流；无 token → 401 `NEWS_MANUAL_AUTH_REQUIRED`；支持轮换 |
| Webhook | HMAC-SHA256（`sha256=` + `timestamp.nonce.body`）、±300s、nonce 10 分钟防重放（落库）、body ≤64KB、60 次/分限流、常量时间比较；密钥可轮换（仅回显一次）。⚠️ **未配置密钥时允许无签名推送**（界面写明"本地可无签名推送"） |

### 13.10 确认数据（Confirm）

- BTC 现货 ETF 净流入/流出：抓取 Farside 页面（尽力而为的正则解析，单位标 `unknown_scrape`），标 `is_eod=true`（**禁止用于盘中硬风控**）；净流出 ≥ `etf_outflow_alert_usd`(5e8) → P1 `etf.flow_alert`。
- FedWatch：仅做可达性探活（`fedwatch_probe`，概率字段为空），标 experimental，不参与任何决策。
- 每 15 分钟轮询；源连续失败 3 次 `UNAVAILABLE`，否则 `STALE`；`/api/news/trust` 展示。

### 13.11 复核队列

`GET /api/news/review-queue`（待复核快讯）、`POST /api/news/review-queue/{id}` 标记 `valid / false_positive / pending`。
⚠️ 当前标记仅更新 `review_status`，**不会反向影响后续分类**（"误报自动加入软屏蔽"在代码中未实现，见 §21 G-10）。

### 13.12 NewsIntel 设置项（`PUT /api/news/settings`）

可改：`enabled, enforce_risk, fail_closed, position_action, reduce_ratio, cancel_open_orders, pre_alerts_min, a_window_before/after_min, b_max_leverage, cooldown_min_a/b, vol_release_enabled/multiple, window_extend_min, window_max_extensions, merge_gap_min, webhook_secret/max_bytes/rate_per_min, manual_rate_per_min, reduce_retry_max, foreign_order_policy, cooldown_b_cancel, cooldown_suppress_hits, window_archive_hour`。
`enforce_risk=false` = "只告警，全部防守动作停用"（顶栏显示 `ALERT ONLY`），前端关闭需输入 `CONFIRM NO-GUARD`；**例外**：恢复失败锁始终强制生效。

### 13.13 指标（`/api/metrics/news-intel`）

`blocks_total, cancels_total, cancel_latency_ms, cancel_fail_total, unknown_order_ratio, foreign_order_total, takeover_total, reduce_stuck_total, tighten_rollback_total, runtime_restart_total, lease_expired_total, recovery_fail_total, blocked_manual_open_total, window_duration_total, cooldown_total, source_failures, clock_tier`。

---

## 14. 回测模块

入口：`POST /api/strategies/{id}/backtest`。

| 项 | 实况 |
| --- | --- |
| 信号引擎 | ✅ 与实盘共用 `evaluate_strategy` |
| 数据 | 请求带 K 线 → 否则取总线内存 K 线 → 不足 50 根则用**确定性合成行情**（240 根，正弦趋势+噪声）兜底 ⚠️ |
| 成本模型 | 手续费 4bps、滑点 2bps（可调）；成本压力测试 = 手续费×1.5 |
| 仓位 | 单笔风险占比 / 止损距离反算；同一时刻最多 1 个持仓 |
| 出场 | 触发止损/止盈（按收盘价判断）或反向信号 |
| 评估分段 | 70/30 切分训练/测试；3 折滚动窗口；成本压力 |
| 指标 | 交易数、胜率、PF、期望、最大回撤、Sharpe(按单笔)、Calmar(绝对盈亏/回撤)、已实现盈亏 |
| 上线门槛 | 测试集 PF>1.2 ∧ 最大回撤<20% ∧ 交易数≥30 ∧ 成本压力后仍盈利 |
| 落库 | `strategy_metrics`（`source=BACKTEST`）；列表页显示 PF/DD/n |

**事件窗对比**：`news_window_filter=off|exclude|only` 或 `news_compare=true`（三模式并列）。

- 在**回放过程中**门控新开仓（权益曲线随之变化）；平仓/止损不受限。
- 窗口来源：请求传入 > 库（`ni_window_state` + 未物化日历事件，按 A 级前 30/后 60 分钟推算）。
- 报告：每模式并列收益/回撤/交易数/胜率/PF/窗内样本占比/被拦信号数，分"全样本/测试集"。
- 判定：`exclude` 风险调整后收益不劣于 `off` ∧ 回撤改善 → `PASS`；否则 `FAIL`（建议 `position_action=none`）；窗内无样本 → `INCONCLUSIVE`；基线<30 笔或窗内<10 笔 → `confidence=LOW`。
- 落库 3 行：`BACKTEST`（含完整对比）、`BT_NEWS_EXCL`、`BT_NEWS_ONLY`。
- 前端：策略页"事件窗对比"按钮 + 弹窗。

✅ 回测与实盘出场口径已对齐：默认只有 SL/TP 出场；反向信号出场为策略参数 `exit_on_reverse_signal`（默认 false，回测与实盘同一开关；实盘反向平仓后不在同一事件反手开仓）。回测仍按收盘价成交，实盘是限价单（G-03 已处理）。

---

## 15. 告警与通知

- ✅ 统一入口 `notifier.emit`：**去重**（`dedupe_key`，默认静默 300s）→ 落库 `alerts` → Windows Toast（PowerShell）→ 可选 Webhook（POST JSON `{level,title,message,payload}`，成功后标 `delivered`）。
- ✅ 每日 08:00 日报（权益、当日 PnL、持仓数、拒单数、告警数；"当日"按交易日时区）。
- 分级：P0（需立即处理）/ P1 / P2。

主要事件（节选）：`BOOT_RECONCILE_FAIL`、`RECONCILE_DRIFT`、`ORPHAN_POSITION`、`MISSING_STOP`、`UNPROTECTED_TIMEOUT`、`WS_DISCONNECT`、`PRIVATE_WS_DOWN`、`AI_CIRCUIT`、`window.enter/exit/extended`、`calendar.pre_alert`、`news.high_severity`、`news_intel.*`（manual_cooldown / foreign_order_seen / order_class_unknown / reduce_failed / reduce_stuck / tighten_* / clock_skew / runtime_restarted / runtime_manual）、`trust.degraded`、`lease.expired`、`etf.flow_alert`、`UNPROTECTED_ORDERS`、`WINDOW_RECOVERY_FAILED`、`DAILY_REPORT`。

⚠️ Toast 实现把标题/内容拼进 PowerShell 脚本，仅剔除了引号，未处理其它特殊字符（见 §21 G-19）。

---

## 16. 可观测性与运维

### 16.1 健康与指标

| 接口 | 内容 |
| --- | --- |
| `GET /health/live` | 存活 + 刷新 watchdog 心跳 |
| `GET /health/ready` | 就绪总览（见 §3.3） |
| `GET /api/metrics/positions` | 活跃持仓、止损版本、保护单 id |
| `GET /api/metrics/latency` | 行情延迟、各通道心跳、时钟偏移 |
| `GET /api/metrics/ai` | 供应商/模型/用量/熔断/失败计数 |
| `GET /api/metrics/reconcile` | 最近 20 次对账 |
| `GET /api/metrics/risk-rejects` | 当日风控拒绝按原因聚合（最近 100 条审计） |
| `GET /api/metrics/news-intel` | 见 §13.13 |
| `GET /api/metrics/strategy/{id}` | 策略汇总 + 最近 10 条回测指标 |

### 16.2 运维脚本

`start-backend.ps1`、`start-frontend.ps1`、`watchdog.ps1`；`backend/scripts/smoke_followups.py` 冒烟脚本。

### 16.3 灾难恢复演练（README 建议）

杀进程重启后核对对账与本地止损恢复；断行情 WS 观察 30s 内降级；手动急停后重启仍生效。

---

## 17. REST API 清单

### 17.1 交易 `/api/trading`
`GET overview` · `GET klines` · `GET orders`(分页+多条件筛选) · `GET reconcile-runs` · `GET alerts` · `GET audit-logs` · `POST positions/{id}/close` · `POST kill-switch` · `GET auto-size-checklist` · `POST auto-size-probe`

### 17.2 策略 `/api/strategies`
`GET ""` · `POST ""` · `PUT /{id}` · `DELETE /{id}` · `POST /{id}/toggle` · `POST /{id}/run-once` · `GET /runs/{run_id}` · `POST /{id}/backtest` · `GET /{id}/metrics`；另 `GET /api/runs/{run_id}`

### 17.3 设置 `/api/settings`
`GET ""` · `PUT ""` · `POST test-openai` · `POST test-gate`（密钥只写不回显，返回 `*_configured` 与掩码）

### 17.4 消息面 `/api/news`
`GET state / calendar / week-summary / feed / confirm / windows/active / trust / settings / review-queue` · `PUT settings` · `POST settings/webhook-secret/rotate` · `POST settings/manual-token/rotate` · `POST review-queue/{id}` · `POST events` · `POST windows/{id}/release` · `POST calendar/import` · `POST calendar/seed-templates` · `POST feed/manual` · `POST webhook/ingest`

### 17.5 指标 / 健康
见 §16.1。

所有业务接口统一返回 `ApiResponse{request_id, ok, error_code, message, data}`（部分错误走 HTTP 异常 `detail`）。

---

## 18. 前端页面功能

全局框架：左侧菜单（交易总览 / 策略管理 / 消息情报 / 流水审计 / 系统设置）；顶栏状态标签（模式、行情源、Feed 延迟、编排器、Gate 状态、Ready 阶段、对账、私有 WS、AI 熔断/预算耗尽、News 阶段/信任度）+ 右上角 Kill Switch；每 5s 轮询概览与就绪。

| 页面 | 功能 |
| --- | --- |
| **交易总览** `/` | 权益/今日盈亏、策略运行数、今日触发/拦截、敞口占比；K 线图（BTC/ETH/SOL，固定 15m，成交标记）；"事件流"时间线；活跃持仓表（方向/数量/开仓价/标记价/止损/止盈/持仓模式/保证金/止损版本/杠杆/浮盈亏）+ **手动市价平仓** |
| **策略管理** `/strategies` | 策略列表（版本、类型、AI 开关、最新回测 PF/DD/n）；新建/编辑三步抽屉（基础 → EMA/ATR/止损止盈倍数 → AI 开关、Prompt、风险占比、杠杆、触发价类型、保护单过期）；启停开关、试运行（轮询结果）、回测、事件窗对比弹窗、指标、归档 |
| **消息情报** `/news` | 阶段/信任/时钟/lease/窗口标签；刷新模板、手动创建事件、导入 CSV；日历表；快讯表 + 粘贴入库；复核队列（有效/误报）；风控姿态 JSON + 活动窗口（剩余时间/合并/延长）+ 人工解除；确认数据；数据源健康；NewsIntel 设置表单（含 Webhook 密钥/Token 轮换，危险项二次确认） |
| **流水审计** `/logs` | 四个 Tab：委托与成交流水、AI 研判与风控审计（含决策快照弹窗）、对账记录、告警；各取最近 50 条 |
| **系统设置** `/settings` | 七张卡：①模式与行情源（含 CONFIRM LIVE）②全局硬风控红线 ③AI 预算 ④Gate 限流与优先级 ⑤AI 供应商与 Gate 连接（含测试按钮）⑥告警配置 ⑦auto_size Testnet 核对 |

前端未覆盖的后端能力见 §21 G-17。

---

## 19. 数据模型（SQLite，`backend/data/gate_ai_trader.db`）

| 分组 | 表 | 说明 |
| --- | --- | --- |
| 业务核心 | `strategies` `positions` `trade_orders` `trade_fills` `order_intents` `position_stops` `strategy_runs` | 策略、持仓、订单、成交、意图日志、止损版本、运行记录 |
| 审计/告警 | `audit_logs` `alerts` `reconciliation_runs` `strategy_metrics` | 决策审计、告警、对账记录、回测/策略指标 |
| 配置 | `system_settings`（单行） | 全部系统参数与密钥 |
| 消息面 | `ni_calendar_events` `ni_window_state` `ni_constraint_snapshots` `ni_news_items` `ni_confirm_metrics` `ni_source_health` `ni_settings` `ni_raw_payload` `ni_reduce_progress` `ni_nonce` `ni_order_class` | 日历、窗口、约束快照、快讯、确认数据、源健康、设置、原始 payload、减仓进度、nonce、订单归类 |

- 迁移方式：`create_all` + `database.py` 里的轻量"缺列补列"，无 Alembic。
- ⚠️ 密钥列名为 `*_enc`，但代码中**没有任何加密/解密**，实际是明文存储（`SECRETS_MASTER_KEY` 配置项同样未被使用）。

---

## 20. 配置参数清单

### 20.1 风控与交易（`system_settings`，括号内为默认值）

| 参数 | 默认 | 状态 |
| --- | --- | --- |
| `account_equity_usdt` | 10000（非 DRY_RUN 每次对账用交易所余额覆盖） | ✅ |
| `max_open_positions` | 3 | ✅ |
| `max_position_notional_pct` | 0.25 | ✅ |
| `max_exposure_multiple` | 3 | ✅ |
| `max_leverage` | 5 | ✅ |
| `cooldown_seconds`（同 symbol） | 900 | ✅ |
| `max_orders_per_day` | 100 | ✅ |
| `daily_loss_limit_pct` / `strategy_daily_loss_pct` / `daily_max_loss_usdt` | 5% / 3% / 300 | ⚠️ 依赖未写入的 PnL，不触发 |
| `consecutive_loss_pause_count/hours` | 4 / 4 | ⚠️ 同上 |
| `max_price_deviation_pct` | 1% | ✅ |
| `min_notional_usdt` | 5 | ✅ |
| `min/max_stop_distance_pct` | 0.3% / 5% | ✅ |
| `funding_rate_max` | 0.1% | ✅ |
| `max_unprotected_ms` | 3000 | ✅ |
| `open_limit_timeout_seconds` | 15 | ✅ |
| `max_market_data_age_ms` | 3000 | ✅ |
| `reconcile_interval_seconds` | 60 | ✅ |
| `dashboard_poll_interval_seconds` | 5 | ✅ |
| `alert_webhook_url` / `alert_silence_seconds` | — / 300 | ✅ |
| `max_slippage_pct` | 0.5% | ✅ 作为**市价平仓滑点监控**：成交价偏离参考价（触发时的标记价）超限发 P1 `SLIPPAGE_EXCEEDED`，**不会阻止止损/平仓**。开仓恒为限价单，无滑点场景（见 §21.4-6） |
| `max_total_notional_pct` | 0.5 | ✅ 已启用：所有持仓名义 + 本单名义 ≤ 权益×该比例，否则 `EXPOSURE_EXCEEDED` |
| `min_margin_ratio` / `margin_ratio_warn` / `margin_ratio_reduce` | 0.2 / 3.0 / 1.5 | ✅ 对账周期读取交易所账户：权益/维持保证金 < `margin_ratio_reduce` → `REDUCE`，< `margin_ratio_warn` → `WARN`（P1）；可用/权益 < `min_margin_ratio` → `LOW_AVAILABLE`。`REDUCE`/`LOW_AVAILABLE` 时 P0 告警并**禁止新开仓**（`MARGIN_LIMIT`）。设置 `margin_auto_reduce=true`（默认 false，界面卡片二可开）后，`REDUCE` 状态下每轮对账会市价减掉**名义最大**仓位的 `margin_reduce_ratio`（默认 50%；剩余不足最小下单量则全平；60 秒冷却；P0 告警）。仅 TESTNET/LIVE，字段名待 Testnet 核对 |
| `max_unrealized_loss_usdt` | 200 | ✅ 全部持仓未实现亏损合计 ≤ −该值时禁止新开仓（`UNREALIZED_LOSS_LIMIT`） |
| `max_drawdown_pct` | 15% | ✅ 权益相对峰值（`equity_peak_usdt`，只升不降）回撤 ≥ 该值时禁止新开仓（`DRAWDOWN_LIMIT`）；`POST /api/trading/reset-drawdown` 以当前权益重置峰值；手改权益/切换执行模式时自动重置峰值 |
| `max_consecutive_losses` | 5 | ✅ 全局（跨策略）最近 N 笔平仓全亏且在 `consecutive_loss_pause_hours` 内 → `COOLDOWN`；与按策略的 `consecutive_loss_pause_count` 并行 |
| `max_open_orders` | 20 | ✅ 未终态订单数 ≥ 该值时禁止新开仓（`EXPOSURE_EXCEEDED`） |
| `trading_day_timezone` | Asia/Shanghai | ✅ 风控日亏/订单数、总览"今日"、日报、风控拒绝统计均按该时区自然日切日 |
| `funding_adverse_window_minutes` / `max_expected_funding_cost_pct_of_risk_budget` / `block_on_stale_funding_data` | 15 / 10% / true | ✅ 方向不利且距下次结算 ≤ 窗口时，预计资金费 = 名义×|费率| > 风险预算×比例 → `FUNDING_TOO_HIGH`；资金费数据超过 5×`funding_cache_max_seconds` 视为过期并拒绝开仓 |
| `auto_flatten_on_drift` | false | ✅ 见 §10.3：仅对无法匹配的孤儿仓位市价平仓 |
| `ai_max_calls_per_minute` | 10 | 💤 |

### 20.2 AI / Gate 限流

`ai_min_interval_seconds`(60) · `ai_max_concurrency`(3) · `ai_daily_call_limit`(500) · `ai_daily_token_limit`(500000) · `ai_daily_cost_limit_usd`(10) · `ai_timeout_ms`(8000) · `ai_failure_policy`(BLOCK_OPEN) · `gate_write_min_interval_ms`(20) · `gate_cancel_min_interval_ms`(10) · `gate_rate_limit_backoff_ms`(200) · `protective_order_priority`(true)

### 20.3 NewsIntel 默认值

见 §13.12 与 `core/news_intel/defaults.py`。

### 20.4 环境变量（`.env`）

`BIND_HOST`、`BIND_PORT`、`DATABASE_URL`、`APP_DATA_DIR`；`SECRETS_MASTER_KEY` 💤（未使用）。

---

## 21. 缺口与待补充清单（重点）

> 每条均注明依据。严重度：**P0**＝可能直接造成资金风险或让风控形同虚设；**P1**＝功能缺失会影响日常使用或验收；**P2**＝完善项。
> 说明：以下为代码静态核对结论；标"按代码推断"的未在 Testnet 实测。

### 21.1 P0：资金安全 / 风控失效

> **状态（2026-12-06）：G-01 ~ G-08 代码与单元测试已补齐（✅）。**标"待 Testnet 核对"的项依赖 Gate 接口字段（`price_orders/{id}`、`position_close`、`accounts`、WS `orders/usertrades`），目前按文档编写、以 mock 单测验证，**上 LIVE 前必须在 Testnet 实测一遍**。
>
> **已用只读脚本核对（2026-12-06，LIVE 账户，仅 GET）**：`python -m scripts.verify_gate_fields --mode LIVE|TESTNET`。已确认字段存在且类型符合预期：`accounts`（`total/available/unrealised_pnl/maintenance_margin/position_margin`）、`positions`、`position_close`（`time(秒)/side/pnl/text/long_price/short_price`，并确认 `side=long` 时 `short_price` 为平仓价、`long_price` 为开仓价）、`account_book?type=fund`（`time/change/type`）、`orders`（`id/text/size/left/fill_price/status/finish_as/is_reduce_only`）、`my_trades`（`id/order_id/size/price/fee`）。下表"依据"栏为原缺口成因，"剩余"栏为本次未做/需注意事项。
>
> **已在 Gate 模拟交易（Testnet）下单实测（2026-12-07）**：`python -m scripts.testnet_e2e`（仅允许 testnet 地址，开 1 张 BTC_USDT 最小仓，结束自动平仓/撤单）。27/29 项通过，已确认：
> - 入口：LIMIT GTC 成交 + 同步建 SL/TP 条件单（`auto_size=close_long`，`status=open`）；`get_positions` 解析正确。
> - 条件单触发：`price_orders/{id}` → `status=finished` + `finish_as=succeeded`；仓位被交易所平掉；`position_close` 出现记录（`long_price/short_price/pnl/pnl_fee…`）。
> - **交易所侧平仓后另一条 SL/TP 仍保持 `open`**（残留风险属实，`finalize_close` 撤残留条件单是必要的）；`cancel_price_order` 成功。
> - Kill Switch：真实撤掉 `t-` 开仓挂单，`foreign_skipped` 逻辑不动手动单。
> - 私有 WS（`futures.orders / usertrades / positions`）在新地址收到推送，字段满足 `fill_ingest`。
> - 历史接口 `orders(finished)` / `my_trades`（含 `fee`）均有数据。
>
> **本次实测发现并已修复/记录的 3 个问题**：
> 1. **Gate 模拟交易地址已变**：REST `https://api-testnet.gateapi.io/api/v4`，WS `wss://ws-testnet.gate.com/v4/ws/futures/usdt`。旧 `fx-api-testnet.gateio.ws` 对「模拟交易」Key 返回 `INVALID_KEY`；`gate_ws` SDK 的 `test_net=True` 仍默认旧 WS 地址，已改为显式传 host（`core/gate_endpoints.py`）；默认值与已存库的旧 URL 均已迁移。
> 2. **条件单 `trigger.expiration` 最小 86400 秒**（小于则 `AUTO_INVALID_PARAM_TRIGGER_EXPIRATION`，开仓后保护失败 → 系统会按设计立即平仓）。已在 `place_price_order` 中钳制到 ≥86400，并给 `protection_expiration_seconds` 加了 `ge=86400` 校验。
> 3. 触发价必须在现价"未满足"一侧，否则 `AUTO_TRIGGER_PRICE_GREATE_MARK / LESS_MARK`；价格在读 ticker 与下条件单之间跳动时极近的触发价也会被拒（竞态，保护失败时系统走"立即平仓"安全路径）。
>
> **仍未实测**：挂单后迟到成交的接管（ORPHAN_ADOPTED）、自动降仓（`MARGIN_AUTO_REDUCE`，需把保证金率压到阈值）、强平/ADL 识别、系统在 TESTNET 模式下的完整策略闭环（需启动后端并让策略真实出信号）。

| # | 缺口 | 依据 | 建议 |
| --- | --- | --- | --- |
| **G-01** ✅ | **已实现盈亏**：此前无写入点 → 现由 `position_closer.finalize_close` 统一计算并写入 `TradeOrder/Position/Strategy`，覆盖本地止损/止盈、手动平仓、反向平仓、无保护超时平仓、事件窗减仓、交易所侧止盈止损/强平、孤儿自动平仓。日亏/连亏熔断、总览今日盈亏、日报、策略胜率随之生效 | `core/position_closer.py`、`core/pnl.py` | 本地平仓的 PnL = 价差 − 平仓手续费 − 开仓手续费（按平仓数量占开仓成交量的比例，来自 `usertrades`）+ 资金费净额（全平时按 `account_book?type=fund` 汇总，失败按 0）；交易所侧平仓直接用 `position_close.pnl`。**剩余**：开仓手续费若在平仓之后才入账则不再回补；资金费接口字段待 Testnet 核对 |
| **G-02** ✅ | **交易所侧止盈/止损/强平**：对账发现"本地有仓交易所无仓"时，先查条件单状态（`finished/succeeded`）与 `position_close` 历史；能解释则置 `CLOSED`、回写 PnL、撤另一张条件单，**不暂停策略、不记漂移**；强平/ADL 发 P0。无法解释才按原逻辑记漂移并暂停策略 | `reconciler._resolve_exchange_close` | **待 Testnet 核对** Gate `price_orders/{id}` 与 `position_close` 字段（`status/finish_as`、`time/side/pnl/text/long_price/short_price`） |
| **G-03** ✅ | **出场逻辑**：新增本地止盈监控（`StopMonitor.scan_once`，保守价、与止损同通道）、DRY_RUN 下止盈可模拟触发；反向信号平仓做成策略参数 `exit_on_reverse_signal`（默认关，走 `evaluate_close`，不受 News 影响）；回测使用同一参数，默认口径与实盘一致 | `stop_monitor.py`、`trading_orchestrator._handle_event`、`backtest/engine.py` | 产品决策 §21.4-1 仍可调整默认值 |
| **G-04** ✅ | **条件单 id 与残留清理**：止损/止盈 id 分别返回并入库（`protection_order_id` / `take_profit_order_id`）；所有平仓路径经 `finalize_close` 撤销残留条件单（已触发的那张除外），失败发 P1 | `gate_client._live_place_order`、`position_closer.cancel_residual_protection` | 止盈条件单下单失败只发 P1 并由本地止盈兜底；对账补挂只补止损，不补止盈 |
| **G-05** ✅ | **挂单后成交**：对账发现孤儿仓位时，匹配最近 24h 的系统开仓订单（方向/合约/有止损、未已关联仓位；`SUBMITTING` 且 <60s 的跳过以免与编排器竞态），按订单建 `Position`+`PositionStop`+本地硬止损（含止盈），复用订单上的条件单 id（失效则补挂止损），订单/意图置 `FILLED`，P1 告警。匹配不到才按孤儿处理。另：ack 路径提交事务后再触发对账，避免 SQLite 写锁争用与误判孤儿 | `reconciler._try_adopt_orphan`、`trading_orchestrator` | 接管后的 `entry_price` 取交易所持仓均价；部分成交按交易所数量 |
| **G-06** ✅ | **私有 WS 入账**：`orders` → 更新订单状态/成交量/均价/意图（交易所 `finished` 为权威，可纠正本地误标）；`usertrades` → 按 `gt-{id}` 去重写 `trade_fills`、累加手续费，系统平仓单的手续费从已记 PnL 中扣除。入账与对账并行触发 | `core/fill_ingest.py`、`private_feed.py` | **待 Testnet 核对** WS 载荷字段（`id/text/size/left/fill_price/status/finish_as`；`id/order_id/size/price/fee`）；非系统订单（`text` 非 `t-`）忽略 |
| **G-07** ✅ | **Kill Switch 真实撤单**：见 §6 第 3 条 | `core/kill_switch.py`、`api/trading.py` | 同时修复了排空事件队列时遇到 STOP 事件会死循环的问题 |
| **G-08** ✅ | **风控红线落地**：总名义上限、`max_open_orders`、未实现亏损上限、最大回撤（峰值+重置接口）、全局连亏、保证金率监控（禁开仓；`margin_auto_reduce` 开启时自动降仓）、资金费持仓成本预算与过期数据拒绝、`auto_flatten_on_drift`（孤儿仓位）。真实权益口径改为"钱包+未实现"（此前取可用余额，仓位占用保证金会被误当成亏损） | `risk_guard.py`、`pnl.py`、`reconciler.py`、`gate_client.get_account` | **说明**：`max_slippage_pct` 改为平仓滑点监控（见 §20.1）；自动降仓默认关闭，需 Testnet 验证后再启用 |

### 21.2 P1：数据与功能完整性

| # | 缺口 | 依据 / 说明 | 建议 |
| --- | --- | --- | --- |
| **G-09** | **没有真实外部日历/新闻源**：日历只有 3 条近似占位模板 + 手工/CSV；快讯靠人工粘贴/Webhook；`data_trust` 因模板本地刷新而基本恒为 OK，"数据源故障静默"指标没有真实意义 | `templates.py`、`runtime._update_trust` | 接入至少一个经济日历源（或定时导入 CSV 目录）；FOMC/NFP/CPI 校准真实日期；信任度基于真实源 |
| **G-10** | **复核队列无闭环**：标记 `false_positive` 不会加入软屏蔽；同词抑制只是计数 | `api/news_intel.py` review_queue_decide | 误报词条写入屏蔽表并在 `classify_headline` 前应用，可恢复 |
| **G-11** | **K 线无历史回填**：不拉 REST 历史 K 线，重启后内存清空；策略要 ≥40 根才评估，15m 需约 10 小时、4h 需约 160 小时预热；NewsIntel tighten/vol 的 ATR 也依赖同一缓存；mock 行情同样要实时累积 | `market_feed.py`、`gate_client` 无 K 线接口 | 启动时按 symbol/周期回填 N 根历史；回填前策略保持 PAUSED 或标记"预热中" |
| **G-12** | **REST 降级不取价**：`_tick_rest` 复用旧价格，降级后行情实质冻结，会很快被判过期、禁开仓；止损 REST 通道也取不到真实独立价（取的是总线价/持仓 raw 的 mark） | `market_feed._tick_rest`、`stop_monitor._rest_poll` | 实现真正的 REST ticker/mark 拉取，作为独立价格源 |
| **G-13** | **现货（spot）只做了信号，没有下单通路**；"market_type=spot"的策略在 TESTNET/LIVE 下会走合约下单 | `gate_client` 全为 `/futures/usdt` | 要么禁用 spot 选项，要么实现现货下单 |
| **G-14** | **信号触发不严格"每根 K 线一次"**：边界外 2% 概率抽样 + 1 秒去重 → 同一根 K 线可能多次触发同方向信号，仅靠 AI 节流、持仓数、同 symbol 15 分钟冷却兜底；且没有"同策略已有持仓则不再开"的显式检查 | `market_feed._evaluate_strategies`、`risk_guard` | 以"已收盘 K 线 ts"为键保证每根最多一次；增加"同策略+同方向已有持仓"检查 |
| **G-15** | **订单取消状态拼写不一致**（`CANCELED` vs `CANCELLED`），筛选/统计会漏；意图表用 `CANCELED` | `event_window.py` vs 其它 | 统一枚举并在读取侧兼容历史数据 |
| **G-16** | **auto_size 核对只是清单**：不持久化、不影响 LIVE 放行 | `auto_size_check.py`、`api/trading.py` | 把核对结果存库，LIVE 切换前强制全部 `VERIFIED` |
| **G-17** | **前端未覆盖的后端能力**：RSI/网格/自定义规则的参数与规则编辑器（策略页只有 EMA/ATR/止损止盈倍数）；NewsIntel 大量参数（`foreign_order_policy`、`cooldown_b_cancel`、`cooldown_suppress_hits`、`reduce_retry_max`、`window_archive_hour`、`webhook_max_bytes`、`manual_rate_per_min`、`pre_alerts_min`、`a_window_before/after_min` 等）；风控参数仅暴露约一半；订单/审计/告警无筛选、分页与导出（固定最近 50 条）；Dashboard 币种与周期写死 | `SystemSettings.tsx`、`NewsIntel.tsx`、`TradeLogs.tsx` | 按使用频率补齐；至少补分页筛选与审计导出 |
| **G-18** ✅ | **"今日"口径**：已按 `trading_day_timezone` 切日（风控、总览、日报、风控拒绝统计）；`ai_budget_day` 与 NewsIntel 归档仍用 UTC，属独立口径 | `core/pnl.py` | — |
| **G-19** | **Windows Toast 注入面**：仅剔除引号即拼 PowerShell 脚本；快讯标题（外部输入）会进入告警文案 | `notifier._toast` | 改用安全的 XML 转义或 `-EncodedCommand`/专用库 |
| **G-20** | **手动事件时区固定 `UTC`**，界面提示"本地可解析字符串"，用户容易误填本地时间 | `api/news_intel.create_event` | 增加时区选择或明确提示按 UTC 解释 |

### 21.3 P2：安全 / 工程化

| # | 缺口 | 说明 |
| --- | --- | --- |
| **G-21** | **密钥明文入库**，`SECRETS_MASTER_KEY` 未接入；Webhook 密钥/本机 token 同为明文。威胁模型为"本机单用户"，但数据库文件未做 ACL 校验 | 实现 DPAPI/Fernet 加密或至少启动时检查文件权限 |
| **G-22** | **无任何登录/鉴权**：同机其它进程或网页（不同源但可直连 8000，CORS 仅限制浏览器读取）都能调用交易/急停/改设置接口；`feed/manual` 之外的写接口均无 token | 对高危接口（kill-switch、settings、positions/close、strategies toggle）统一加本机 token |
| **G-23** | **费用估算为固定单价**，与实际模型价格无关，预算控制只能当粗略限流 | 按供应商/模型维护价格表 |
| **G-24** | **指标/对账无外部持久化与可视化**：只有 JSON 接口，无趋势图、无 Prometheus 导出 | 视需要补 |
| **G-25** | **无数据库迁移体系与备份**：靠 `create_all` + 手写补列；SQLite 无自动备份/定期 VACUUM，`-wal` 文件已达 3MB+ 且会持续增长 | Alembic + 每日备份 |
| **G-26** | **测试面偏窄**：现有 chaos/unit 主要覆盖 NewsIntel 合并、tighten 回滚、Tier1 安全、幂等；交易主链路（下单→保护→止损触发→对账）、RiskGuard 全量规则、回测、Gate 签名均无自动化测试 | 见 §22 |
| **G-27** | 内存状态重启即丢：K 线、`hard_stops` 靠对账重建、`_released` 守卫、takeover 注册表、AI 节流时间戳 | 评估哪些需要持久化 |

### 21.4 需要你拍板的产品决策

1. **出场策略**：是否只依赖"固定 ATR 止损/止盈"，还是要加入"反向信号平仓/移动止损/时间止损"？（决定 G-03 范围）
2. **现货**：做不做？不做就从界面移除 spot。
3. **事件源**：日历与快讯要不要接真实外部源？接哪一个（决定 G-09 的工作量与 `fail_closed` 是否有意义）。
4. **LIVE 资金上限**：目前没有总敞口/回撤/保证金率硬线（G-08），LIVE 前必须决定实现哪几条。
5. **鉴权**：本机单用户是否接受"无鉴权"，还是对高危接口加 token（G-22）。
6. **开仓单类型**：只用限价单（现状）是否够用？限价偏保守、可能错过行情；要不要提供"市价/IOC + 滑点保护"（`max_slippage_pct` 目前闲置）。
7. **多账户 / 多交易所**：目前明确不支持，是否需要预留。

---

## 22. 测试覆盖现状

位置：`backend/tests`。

| 文件 | 覆盖 |
| --- | --- |
| `unit/test_constraint_merge.py` | 约束合并矩阵 |
| `unit/test_risk_guard_order.py` | 风控顺序（News 在幂等之前等） |
| `unit/test_p0_fixes.py`（28 例） | P0 缺口 G-01…G-08：PnL 计算与入账、残留条件单撤销、交易所侧止盈/强平识别、挂单后成交接管、WS 入账、Kill Switch 真实撤单、各新增风控规则、本地止盈、回测出场口径、编排器止盈/反向平仓接线、手续费与资金费入账、滑点监控、保证金自动降仓 |
| `unit/test_tier1_safety.py`（10 例） | UNKNOWN 本地接管、watchdog 重启、release 后 30s 不重进、reduce_stuck 告警 |
| `unit/test_tighten_rollback.py`（9 例） | tighten 超时回滚与故障注入 |
| `chaos/test_chaos_matrix.py`、`chaos/test_idempotency.py` | 混沌矩阵与幂等 |
| `scripts/smoke_followups.py` | 冒烟 |

未覆盖：RiskGuard 旧有规则逐条、下单主链路与无保护窗口（真实 Gate）、Reconciler 的 QTY_SYNC/意图分支、TimeSync、回测引擎与判定、Webhook/手动推入鉴权、前端。
运行方式：`cd backend; .\.venv\Scripts\python -m pytest -q`（已加入 `pytest.ini`，`asyncio_mode=auto`；`pytest`/`pytest-asyncio` 已写入 `requirements.txt`）。
