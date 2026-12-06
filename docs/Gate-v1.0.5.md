# 产品与技术需求文档（PRD）：智能体量化交易系统（Gate 直连 · 单通道编排）

**版本：v1.0.5（在 v1.0.4 基础上做安全与可运维性加固）**
**修订日期：2026-12-06**
**文件名：`Gate-v1.0.5.md`（与内容版本一致）**

---

## 版本变更摘要

### v1.0.4 → v1.0.5（本稿）

工程架构不动，补齐"钱不会莫名其妙没了"的部分：

1. **新增第 7 节「资金安全与灾难恢复」**：意图日志（先落库再发单）、启动三方对账、孤儿仓位处理、无保护窗口上限。
2. **新增第 9 节「风控参数表」**：所有红线写成带默认值的表格，并规定检查顺序。
3. **新增第 10 节「回测与评估」**：指标定义、walk-forward、上线门槛。
4. **新增第 11 节「告警与运维」**：告警事件清单、watchdog、每日报告。
5. **新增第 12 节「测试矩阵」**：429 / 断线 / 部分成交 / 崩溃重启等混沌用例。
6. **修正项**：
   - 7.4 明确定义"开仓成交 → 挂上保护单"之间的**无保护窗口**，并要求 `StopMonitor` 在订单受理时即登记本地止损；
   - 4.5 要求止损**优先使用 `auto_size=close_long/close_short`**，仓位变化后必须重算保护单；
   - 4.1 强制注入 `reduceOnly`，新增价格/数量合法性校验与时钟同步；
   - 4.2 新增 AI **超时预算（默认 8s）、熔断、SL/TP 夹取**；
   - 4.5 行情过期仅停"开仓"，止损必须有**独立 REST 轮询兜底**；
   - 4.4 对账改为**事件驱动为主、60s 周期兜底**；
   - 4.1 启动时校验 Gate Key 权限与 IP 白名单；
   - 5.1 新增 `/api/metrics/*` 可观测性接口；
   - 版本号与文件名统一为 v1.0.5。

### 自 v1.0.3 继承的业务约束（仍有效）

1. 条件单仅普通条件单/计划委托；TrailOrder 禁止。
2. Gate 写入限流：令牌桶/最小间隔、429 退避、保护性平仓优先。
3. 不支持 `dual_plus`；`pos_margin_mode` 显式记录。
4. `funding_interval` 可能动态变化，缓存不得跨结算点。
5. AI 供应商：`openai` | `deepseek`（默认 `gpt-4o-mini` / `deepseek-reasoner`）。
6. 本机 `127.0.0.1`、免登录、Windows 首选；前端仅 HTTP 轮询。

---

## 1. 项目概述与核心架构

### 1.1 目标

构建可落地的全栈自动化量化交易系统：Web 配置多策略，后台 7×24 盯盘、AI 定性研判、硬风控拦截、自动下单与止损补救。解决「全靠大模型下单 → 延迟高、费 Token、易幻觉」的问题——**指标与风控必须确定性代码执行，AI 只做过滤与止盈止损微调**。

**第一优先级不是收益，是"任何单点故障都不会造成不可控亏损"。**

### 1.2 核心架构：单通道统一编排

单一后端进程内完成行情感知、策略信号、AI 研判、风控与 Gate 执行，用内存状态总线共享最新价、K 线、止损线与运行指标。

```
┌──────────────────────────────────────────────────────────────────────────┐
│                     Trading Runtime（单进程统一编排）                        │
│                                                                          │
│  MarketFeed ──▶ Indicators / StrategyEngine ──▶ EventQueue               │
│  (gate-ws + REST兜底)      │                        │                    │
│                            │                        ▼                    │
│                     StopMonitor              TradingOrchestrator          │
│                   (双通道只减仓补救)                  │                    │
│                            │         ┌──────────────┼──────────────┐     │
│                            │         ▼              ▼              ▼     │
│                            │      AI Agent      RiskGuard     GateClient │
│                            │   (OpenAI/DeepSeek)  (硬风控)    (REST/WS)   │
│                            └──────────┴──────────────┴──────────────┘     │
│                                         │                                │
│                    ┌────────────────────┼───────────────┐               │
│                    ▼                    ▼               ▼               │
│              Reconciler            Notifier        SQLite + Bus         │
│          (启动/事件/周期对账)     (告警/日报)                            │
└──────────────────────────────────────────────────────────────────────────┘
                ▲ HTTP 轮询（默认 5s）
                │
         Web 控制台（Vite + React + Ant Design）
```

**职责划分**

| 模块 | 职责 | 是否调用 LLM |
| --- | --- | --- |
| `MarketFeed` | 订阅 Gate 公共 WS；断线自动降级为 REST 轮询；合成已收盘 K 线 | 否 |
| `StrategyEngine` | 确定性信号（EMA/RSI/网格/自定义规则） | 否 |
| `StopMonitor` | 双通道比对 `hard_stops`，触发只减仓市价补救 | 否 |
| `TradingOrchestrator` | 消费信号/手动试运行；串行化同 symbol 交易写 | 协调 |
| `OpenAIAgent` | 结构化 JSON 研判（可关；超时/熔断/降级） | 是 |
| `RiskGuard` | 急停/白名单/冷却/敞口/价格合法性/仓位反算等 | 否 |
| `GateClient` | 余额/持仓/资金费/杠杆/下单/条件单/撤单/对账 | 否 |
| `Reconciler` | 启动三方对账、事件驱动对账、漂移处置 | 否 |
| `Notifier` | 本地弹窗/日志/webhook 告警、每日权益报告 | 否 |

**运行要点**

1. 仅用**已收盘 K 线**算指标，避免信号闪烁；K 线收盘以**交易所服务器时间**为准。
2. 开仓必须先落"意图日志"再发单；成交后**立即**挂交易所原生止损。空窗期由本地止损覆盖（见 7.4）。
3. 同 `symbol` 交易写操作加异步锁；开仓信号可合并去重，止损/平仓/急停不得丢弃。
4. 订单/持仓：**私有 WS 事件驱动为准 + 60s REST 对账兜底**；启动时必须先对账后交易。
5. Dry-Run：`GateClient` 走进程内 Mock，不访问真实下单接口。
6. 单实例文件锁 + 外部 watchdog 自动重启；重启后对账未通过则拒绝开仓。

---

## 2. 技术栈与目录

### 2.1 技术栈

- **后端（Python 3.11+）**
  - FastAPI + Uvicorn（仅绑 `127.0.0.1`）
  - SQLite + SQLAlchemy 2.0（`aiosqlite`，WAL 模式）
  - 行情：`gate-ws`（实时）+ Gate REST（兜底）
  - 交易执行：自研 `GateClient`（httpx/官方 REST + 可选私有 WS），**无 MCP**
  - AI：`openai` SDK（`base_url` 兼容 OpenAI / DeepSeek）
  - 计算：`pandas`、`numpy`
- **前端（Node.js 20+）**
  - Vite 8 + React 19 + TypeScript，Ant Design 6、`lightweight-charts`、Axios
- **回测**：与实盘**共享同一份指标/策略代码**（禁止两套实现），pandas 向量化 + 事件回放

### 2.2 目录结构（落盘仓库根，如 `gate-boot/`）

```
gate-boot/
├── backend/
│   ├── app/
│   │   ├── main.py                 # 启动、生命周期、本机 CORS、文件锁、watchdog 心跳
│   │   ├── config.py
│   │   ├── database.py             # WAL、迁移
│   │   ├── models.py
│   │   ├── schemas.py
│   │   ├── core/
│   │   │   ├── shared_bus.py
│   │   │   ├── indicators.py       # 实盘/回测共用
│   │   │   ├── strategy_engine.py  # 实盘/回测共用
│   │   │   ├── market_feed.py      # WS + REST 兜底
│   │   │   ├── stop_monitor.py     # 双通道本地止损补救
│   │   │   ├── trading_orchestrator.py
│   │   │   ├── openai_agent.py
│   │   │   ├── risk_guard.py
│   │   │   ├── gate_client.py
│   │   │   ├── gate_api_map.py
│   │   │   ├── reconciler.py       # 三方对账、漂移处置
│   │   │   ├── notifier.py         # 告警与日报
│   │   │   └── time_sync.py        # 交易所时间偏移
│   │   ├── backtest/
│   │   │   ├── engine.py           # 事件回放、滑点/手续费模型
│   │   │   └── report.py           # 指标计算与报告
│   │   └── api/
│   │       ├── strategies.py
│   │       ├── trading.py
│   │       ├── settings.py
│   │       └── metrics.py          # 新增：可观测性
│   ├── tests/
│   │   ├── unit/                   # gate_api_map、风控、状态机
│   │   └── chaos/                  # 429/断线/部分成交/重启
│   ├── requirements.txt
│   └── .env.example
├── frontend/
│   └── src/pages/{Dashboard,StrategyManager,TradeLogs,SystemSettings}.tsx
├── README.md
└── start-backend.ps1 / start-frontend.ps1
```

**已删除/不再出现**：`local_mcp_client.py`、MCP SDK 依赖、`gate_local_mcp_cmd`、供应链哈希校验、npx 拉包流程。

---

## 3. 数据模型（要点）

表：`strategies`、`positions`、`trade_orders`、`trade_fills`、`audit_logs`、`strategy_runs`、`system_settings`，**新增**：`order_intents`、`position_stops`、`strategy_metrics`、`alerts`、`reconciliation_runs`。

- **`order_intents`（意图日志，新增）**：`client_order_id`(唯一)、`symbol`、`side`、`type`、`qty`、`price`、`reduce_only`、`status`(PENDING/SENT/ACKED/FILLED/FAILED/UNKNOWN)、`attempts`、`created_at`、`last_error`。**发单前先写库**。
- **`position_stops`（新增）**：本地权威止损线，与交易所保护单双向校验；记录 `protection_order_id`、`qty`、`version`（每次仓位变化递增）。
- **`strategy_metrics`（新增）**：按策略聚合 PnL、胜率、盈亏比、最大回撤、交易数。
- **`system_settings`**：删除 MCP 相关字段，保留/使用 `execution_mode`、`mock_market`、`kill_switch`、风控阈值、AI 预算、`ai_provider` / `openai_*`、Gate 密钥与 base_url、写入限流、资金费策略、**告警配置**。
- 持仓：`position_mode`、`pos_margin_mode`、保护单与 `protection_expiration`、**`stop_version`**。

---

## 4. 核心模块规范

### 4.1 `GateClient`（`core/gate_client.py`）

- Dry-Run：进程内 Mock 余额/持仓/成交；不得触达真实下单。
- Testnet/Live：使用对应 base_url 与密钥；测试网与实盘凭据不得混用。
- 能力：查余额/持仓/订单成交、市场元数据、资金费、设置杠杆、限价/市价开仓、只减仓平仓、普通条件止损止盈、撤单；**禁止** TrailOrder、自动改持仓模式、提现/划转。
- **强制 `reduceOnly`**：平仓路径由 `GateClient` 注入，不信任上层传入；开仓路径显式 `reduce_only=false`。
- **价格/数量合法性（新增）**：
  - 限价偏离最新价/标记价超过 `max_price_deviation_pct`（默认 1%）→ 拒绝；
  - 数量按 lot size 取整、价格按 tick 取整；
  - 名义价值 < `min_notional`（默认 5 USDT）→ 拒绝；
  - 价格 ≤0、NaN、Inf → 拒绝。
- **时间同步（新增）**：启动时请求交易所时间，偏移 >5s 告警、>30s 拒绝启动；运行中每小时复核。
- **密钥权限自检（新增）**：Live 启动校验 Key 可只读访问合约账户；文档要求创建 Key 时**只勾选合约交易、关闭提现、绑定 IP 白名单**，并在 Settings 页固化为检查项。
- 所有 `price_type` / `position_mode` / `pos_margin_mode` / TIF 经 `gate_api_map.py` 转换。
- 写入路径：令牌桶（`gate_write_min_interval_ms` / `gate_cancel_min_interval_ms`）、429 指数退避最多 2 次、保护性请求优先；**重试仅对幂等操作**，订单重试必须复用同一 `client_order_id`，否则禁止重试；耗尽则订单 `UNKNOWN` 交 Reconciler。
- `health_check()`：校验密钥配置、REST 连通、时间偏移、抽样只读查询；失败则 Live Ready=false。

### 4.2 AI 研判器（`core/openai_agent.py`）

- `ai_provider`：`openai` | `deepseek`；DeepSeek 预设 `https://api.deepseek.com/v1` + `deepseek-reasoner`。
- 强制 `AgentDecisionSchema`（`approve` / `confidence` / `adjusted_sl_atr` / `adjusted_tp_atr` / `reasoning`）；不得因供应商放宽 Schema。
- AI 不可生成数量、杠杆、交易对、方向；最终方向来自策略，数量来自 RiskGuard。
- **超时与熔断（新增）**：单次调用超时 `ai_timeout_ms`（默认 8000）；超时按 `AI_UNAVAILABLE` 处理（Live 拒开仓）；连续 3 次失败/超时 → 熔断 5 分钟并告警，期间全部视为 AI_UNAVAILABLE。
- **参数夹取（新增）**：`adjusted_sl_atr` 夹取到 [1.0, 2.5]，`adjusted_tp_atr` 夹取到 [1.5, 6.0]；夹取后若止损距离超出 RiskGuard 允许区间，直接拒单。
- **预算**：AI 账户级限流与日预算（调用次数 + token）；预算耗尽 `BLOCK_OPEN`。
- 无 Key：Dry-Run 可标记「模拟」；Live 默认 `AI_UNAVAILABLE` 拒开仓（除非显式本地规则降级）。

### 4.3 RiskGuard

**检查顺序（固定，短路返回）**：

```
急停 → 幂等(client_order_id) → 白名单 → 价格合法性
→ 资金费率阈值 → 敞口/杠杆 → 单策略日亏/连亏冷却
→ AI 预算/熔断 → 仓位反算 → 下单
```

- 仓位反算公式：

```
stop_distance = |entry - stop| / entry
qty = (equity × risk_per_trade_pct) / stop_distance
notional = qty × entry
if notional > equity × max_exposure_multiple → qty 按上限截断
qty 按 lot size 向下取整
```

- 拒绝码：`KILL_SWITCH`、`DUPLICATE_INTENT`、`SYMBOL_NOT_ALLOWED`、`PRICE_INVALID`、`FUNDING_TOO_HIGH`、`EXPOSURE_EXCEEDED`、`DAILY_LOSS_LIMIT`、`COOLDOWN`、`AI_BUDGET_EXHAUSTED`、`LEVERAGE_SET_FAILED`、`DUAL_PLUS_FORBIDDEN`、`STOP_INVALID`。

### 4.4 TradingOrchestrator

- 消费策略信号、定时巡检、`run-once`（只分析，任何模式不得真实下单）。
- 流程：指标快照 →（可选）AI → RiskGuard → 写意图日志 → `GateClient` 设杠杆/下单 → 确认成交 → **挂保护单** → 注册 `hard_stops` + `position_stops`。
- **对账（更新）**：成交/平仓/拒单由私有 WS 事件驱动触发单 symbol 对账；60s 周期做全量兜底；对账结果写 `reconciliation_runs`。
- AI 账户级限流与日预算；预算耗尽 `BLOCK_OPEN`。

### 4.5 MarketFeed / StopMonitor

- Mock 与 Gate WS 可切换；Testnet/Live 拒绝 `mock_market=true` 的交易写。
- **行情分级（更新）**：
  - WS 正常：实时价驱动；
  - WS 断线 >30s：告警 + 降级 REST 轮询（默认 1s）；
  - 行情过期（默认 3000ms）：**只停止新开仓**，止损继续工作。
- **StopMonitor 双通道**：WS 行情 + 独立 REST 轮询线程，两者取最保守值；触发后 `one-shot` 锁，失败重试退避，禁止反向开仓。
- **止损数量同步（新增）**：优先使用条件单 `auto_size=close_long/close_short`（按当前仓位自动平）；若必须指定数量，则 `position_stops.qty` 与交易所持仓每次变化后重算，版本号不一致时撤旧挂新。
- 止损与手动平仓互斥；只减仓。

### 4.6 Reconciler（新增）

- **启动对账（强制）**：读 `order_intents` 中非终态 / `positions` / 交易所持仓与挂单三方比对：
  - 有仓无止损 → 立即补挂并告警；
  - 有止损无仓 → 撤单；
  - 数量不一致 → 以交易所为准，重挂止损；
  - 存在无法归属的 `UNKNOWN` 订单 → 禁止开仓，人工确认。
- **漂移处置**：仓位与本地不一致 → 停止该策略 → 告警；`auto_flatten_on_drift`（默认 false）开启时自动平仓。
- **孤儿检测**：交易所存在持仓但本地无记录 → 只读确认后告警，不自动平（避免误伤手动仓位）。

### 4.7 Notifier（新增）

- 事件 → 通道：本地弹窗（Windows toast）+ 日志 + 可选 webhook。
- 每日 08:00 权益报告：权益、当日 PnL、持仓、拒单原因分布、告警数。
- 去重与静默：同类告警 5 分钟内合并。

---

## 5. API 与前端

### 5.1 REST

- `/api/trading/*`：overview、klines、orders、audit-logs、平仓、kill-switch
- `/api/strategies/*`：CRUD、toggle、run-once；`GET /api/runs/{run_id}`
- `/api/settings`：读写；`POST /api/settings/test-openai`；`POST /api/settings/test-gate`
- `/api/metrics/*`（新增）：`/positions`、`/latency`、`/ai`、`/reconcile`、`/risk-rejects`、`/strategy/{id}`
- `/health/live`、`/health/ready`（含 boot 阶段、Gate 连通、时间偏移、对账状态、限流状态、watchdog 心跳；无 MCP 字段）

### 5.2 前端四页

1. **Dashboard**：权益/盈亏、策略数、拦截数、敞口、K 线、事件流（HTTP 轮询）、持仓表（含持仓/保证金模式/止损版本）。顶栏：模式、行情源、编排心跳、Gate 状态、AI 预算与熔断状态、Kill Switch。
2. **StrategyManager**：三步表单；`GRID_DYNAMIC` 仅 Dry-Run/Testnet；每策略展示 `strategy_metrics`。
3. **TradeLogs**：委托流水 + AI/风控审计 + 对账记录。
4. **SystemSettings**：模式与行情、风控红线、AI 预算、Gate 限流、AI 供应商 + Gate Key、**告警配置**（webhook/静默）。切 Live 需输入 `CONFIRM LIVE` 并展示 Key 权限自检结果。

---

## 6. 运行边界

1. 单账户、仅 Gate；现货 + USDT 永续；本机免登录；`bind_host` 禁止 `0.0.0.0`。
2. 出网：Gate REST/WS、用户配置的 AI `base_url`、告警 webhook。
3. 单实例文件锁（`%LOCALAPPDATA%/gate-ai-trader/instance.lock`）+ 外部 watchdog（Windows 任务计划/NSSM）每 60s 检查心跳，异常重启。
4. Live 门槛：Gate `health_check` 通过（含时间偏移与 Key 权限）、风控与预算已配置、启动对账通过、二次确认；启动后默认不开仓直至用户启策略。
5. `CUSTOM_RULE` 保存时校验；现货禁止 `SHORT`。
6. 不实现：登录/多用户、公网暴露、后端→前端推送 WS、MCP。**告警为本地 + 可选 webhook，不做邮件/Telegram 账号体系。**

---

## 7. 订单 / 持仓 / 对账（含资金安全）

### 7.1 订单状态机

`CREATED` → `SENT` → `ACKED` → `PARTIAL` → `FILLED` / `CANCELED` / `REJECTED` / `UNKNOWN`（超时未知须对账，禁止盲目重报）。

### 7.2 撮合与下单类型

- 开仓限价 GTC + 本地超时撤单；市价/平仓/止损补救 IOC；FOK/POC 首版禁用。
- 市价单必须带 `max_slippage_pct`（默认 0.5%）保护：超限改为限价 IOC 或拒绝。

### 7.3 保护单

- 保护单带 `expiration`；过期且仓未平 → `RECONCILIATION_REQUIRED`。
- 条件单字段：`initial`（触发价）、`price`（0=市价）、`rule`（≥/≤）、`expiration`、`auto_size`，**上 Testnet 逐项核对**。
- 仓位每次变化（部分成交/加仓/部分平仓）→ `stop_version++` → 撤旧挂新或依赖 `auto_size`。

### 7.4 无保护窗口（新增，核心）

定义：**从开仓订单受理到交易所保护单确认挂上**的时间窗。

| 约束 | 默认值 |
| --- | --- |
| 最大无保护时间 | 3s |
| 最大无保护名义 | 单笔风险的 2 倍 |
| 覆盖手段 | 订单受理即登记本地止损（按最坏成交价 = 限价 ± 最大滑点） |
| 超时处置 | 保护单 3s 未确认 → 立即市价平仓并告警 |

### 7.5 资金费

开仓前读 `funding_rate` / `funding_interval` / `funding_next_apply`；缓存 ≤60s 且不跨结算点；`|funding_rate| > 0.1%/8h` 默认拒开（可配置）。

---

## 8. 资金安全与灾难恢复（新增）

| 场景 | 预期行为 |
| --- | --- |
| 进程崩溃（有持仓） | 交易所保护单仍在；重启后先对账，未通过禁止开仓 |
| 进程崩溃（订单已发未记录） | 意图日志已有记录（先写后发）；重启按 `client_order_id` 查询真实状态 |
| 断网（WS+REST 全断） | 交易所保护单兜底；恢复后立即对账，漂移则告警 |
| 限流耗尽 429 | 保护性请求优先；订单转 `UNKNOWN` 交对账，不盲目重报 |
| 保护单被交易所撤销/过期 | Reconciler 发现"有仓无止损" → 立即补挂 + 告警 |
| 账户保证金率过低 | 监控维持保证金率 <300% 告警，<150% 强制减仓（可配置） |
| 连续亏损 | 连亏 4 笔暂停该策略 4h；账户日亏 5% 全停 |
| 手动干预 | 支持一键平仓 / Kill Switch；Kill Switch 持久化，重启后仍生效 |

**恢复顺序（重启固定流程）**：读锁 → 校验时间偏移 → 拉交易所持仓/挂单 → 比对意图日志 → 修复止损 → 通过才允许开仓。

---

## 9. Gate API 对齐

### 9.1 `price_type`（仅普通条件单，**必须 Testnet 实测核对**）

| 业务枚举 | 条件单整数 | TrailOrder（禁止） |
| --- | --- | --- |
| LAST | 0 | 1 |
| MARK | 1 | 3 |
| INDEX | 2 | 2 |

`to_price_type(CONDITIONAL, …)` 唯一入口；`TRAIL` 抛 `FEATURE_DISABLED`。

**核对清单（逐项实测，不得只凭文档）**：
1. 条件单 `rule` 语义（多单止盈 ≥ / 止损 ≤）；
2. `auto_size` 取值与生效条件；
3. 条件单是否接受 `reduceOnly`；
4. `expiration` 单位（秒）与过期行为；
5. `stop_profit` / `stop_loss` 二选一还是可同时；
6. Testnet 与 Live 的字段差异。

### 9.2 写入限流默认

| 操作 | Gate 上限 | 默认配置 |
| --- | --- | --- |
| 下单/改单 | 100 r/s | `gate_write_min_interval_ms=20`（≤50 r/s） |
| 撤单 | 200 r/s | `gate_cancel_min_interval_ms=10`（≤100 r/s） |

限流为共享桶，保护性平仓预留配额（建议 20%）。

### 9.3 持仓 / 保证金

- `position_mode`：`single`/`dual` 支持；`dual_plus` 禁新开仓。
- `pos_margin_mode`：`cross`/`isolated`；禁止用 `leverage==0` 推断。

---

## 10. 风控参数表（新增）

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `risk_per_trade_pct` | 1.0% | 单笔风险占权益比例 |
| `max_exposure_multiple` | 3x | 名义敞口 / 权益 |
| `max_leverage` | 5x | 单 symbol 杠杆上限 |
| `max_positions` | 2 | 同时持仓数 |
| `max_price_deviation_pct` | 1.0% | 限价偏离拒绝阈值 |
| `max_slippage_pct` | 0.5% | 市价滑点保护 |
| `min_stop_distance_pct` | 0.3% | 防噪音打损 |
| `max_stop_distance_pct` | 5.0% | 止损过宽拒单 |
| `daily_loss_limit_pct` | 5% | 账户日亏熔断 |
| `strategy_daily_loss_pct` | 3% | 单策略日亏上限 |
| `consecutive_loss_pause` | 4 笔 / 4h | 连亏冷却 |
| `max_orders_per_day` | 100 | 防失控 |
| `max_unprotected_ms` | 3000 | 无保护窗口 |
| `funding_rate_max` | 0.1%/8h | 资金费拒开阈值 |
| `margin_ratio_warn` | 300% | 保证金率告警 |
| `margin_ratio_reduce` | 150% | 强制减仓 |
| `ai_timeout_ms` | 8000 | AI 调用超时 |

所有参数可在 Settings 调整，但**只能收紧不能放宽**超过硬上限。

---

## 11. 回测与评估（新增）

- **同一份代码**：指标/策略/风控与实盘共用，禁止"回测一套、实盘一套"。
- **数据**：已收盘 K 线，交易所时间；处理缺口、重复、维护窗口。
- **成本模型**：手续费（taker/maker 分别建模）、滑点（按 ATR 或固定 bps）、资金费率。
- **指标**：交易数、胜率、盈亏比(PF)、期望值、最大回撤、年化、Sharpe、Calmar、最大连亏。
- **样本切分**：训练/样本外 70/30；walk-forward 至少 3 折。
- **上线门槛（建议）**：
  1. 样本外 PF > 1.2；
  2. 最大回撤 < 20%；
  3. 样本外表现不低于样本内的 70%；
  4. 交易数 ≥ 30（统计显著）；
  5. 成本敏感度测试：手续费 ×1.5 后仍为正。
- **报告落盘**：每次回测生成 `strategy_metrics` 记录，供前端对比。

---

## 12. 告警与运维（新增）

### 12.1 告警事件清单

| 事件 | 级别 | 触发 |
| --- | --- | --- |
| 进程心跳丢失 | P0 | watchdog 60s 未更新 |
| WS 断线 >30s | P1 | MarketFeed |
| 对账漂移 | P0 | Reconciler |
| 有仓无止损 | P0 | Reconciler |
| 保护单过期 | P1 | 条件单轮询 |
| 连续亏损触发冷却 | P1 | RiskGuard |
| AI 熔断 | P2 | OpenAIAgent |
| 429 频发（>10 次/分钟） | P2 | GateClient |
| 保证金率 <300% | P1 | 账户监控 |
| 余额不足 / Key 失效 | P1 | health_check |
| 时间偏移 >5s | P2 | time_sync |

### 12.2 运维要求

- 日志：按天轮转，保留 30 天；关键事件含 `client_order_id`。
- 磁盘：剩余 <1GB 告警。
- 电源：Windows 关闭睡眠/休眠，开机自启。
- 每周一次演练：模拟断网、杀进程、手动平仓，验证恢复流程。

---

## 13. 测试矩阵（新增）

| 场景 | 做法 | 通过标准 |
| --- | --- | --- |
| 429 限流 | Mock 返回 429 | 退避重试，不重复下单，订单最终一致 |
| WS 断线 | 断开行情 | 30s 内降级 REST，止损仍触发 |
| 部分成交 | 模拟分批回报 | 止损数量随仓位更新，无超额平仓 |
| 重复回报 | 同一 `client_order_id` 回两次 | 幂等，只处理一次 |
| 崩溃重启 | kill -9 后重启 | 对账通过，无重复开仓/无裸仓 |
| 保护单过期 | 条件单设极短 expiration | 触发对账并补挂/平仓 |
| 价格跳空 | 行情跳 5% | 滑点保护生效，止损按市价成交 |
| 时钟偏移 | 系统时间改 +60s | 启动被拒绝或告警 |
| 限流耗尽 | 塞满令牌桶 | 保护性平仓优先，其余排队 |

---

## 14. 验收要点

1. 无 Key 启动：Mock 行情 + Dry-Run 闭环；模拟 AI 不得冒充 OpenAI/DeepSeek。
2. 无 MCP 进程、无 npx 拉 `gate-local-mcp`。
3. 单通道：信号→AI→风控→`GateClient` 可审计；急停持久化。
4. `test-gate` / Ready 反映 Gate 连通、时间偏移、Key 权限，而非 MCP 供应链状态。
5. DeepSeek / OpenAI 切换、Schema 失败降级、限流与 `dual_plus` 拒绝、资金费缓存不跨结算点、保护单过期对账。
6. 服务仅听 `127.0.0.1`。
7. **崩溃重启后对账通过；有仓必有止损；无保护窗口 <3s。**
8. **回测与实盘同一份策略代码；上线门槛全部达标。**

---

## 15. 迁移说明（相对旧代码骨架）

1. 删除 `local_mcp_client` 与 MCP 依赖；新增/补齐 `gate_client.py`。
2. 用 `market_feed` + `trading_orchestrator` + `stop_monitor` 替换双通道叙事。
3. 新增 `reconciler.py`、`notifier.py`、`time_sync.py`、`order_intents` 表。
4. Settings/API/UI 去掉 MCP 配置，改为 `test-gate`；新增告警配置与 metrics 页。
5. README 删除 MCP 供应链与 npx 专节，补 Gate Key 权限创建说明（只开合约、禁提现、IP 白名单）。

---

## 16. 开箱与文档

- Windows：`start-backend.ps1` / `start-frontend.ps1`；另提供 `watchdog.ps1`（任务计划注册）。
- README：本机绑定、Dry-Run 默认、AI 供应商表、Live 确认步骤、Gate 密钥轮换、告警配置、灾难恢复演练步骤。
- 代码禁止核心路径 `# TODO` 占位；无 Key 可演示。

---

## 附：上线三阶段（建议）

| 阶段 | 时长 | 资金 | 门槛 |
| --- | --- | --- | --- |
| 纸面 / Dry-Run | 2 周 | 0 | 信号与人工判断一致率 >80% |
| Testnet | 2 周 | 测试币 | 连续 7 天无 P0 告警，对账零漂移 |
| Live 小资金 | 4 周 | 500U，风险 0.5% | 实盘 PF > 1.0，最大回撤 <10% |
| 加资金 | — | 逐步 | 每阶段回撤与执行偏差达标后再加 |

**任何阶段出现"有仓无止损"或"对账漂移"，立刻回退一级重来。**
