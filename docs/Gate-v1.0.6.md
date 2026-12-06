# 产品与技术需求文档（PRD）：智能体量化交易系统（Gate 直连 · 单通道编排）

**版本：v1.0.6（在 v1.0.5 基础上完成落地补齐与可验证性加深）**  
**修订日期：2026-12-06**  
**文件名：`Gate-v1.0.6.md`（与内容版本一致）**  
**继承：`Gate-v1.0.5.md` 全部业务约束与安全红线；本稿以「已实现对照 + 加深能力」为主。**

---

## 版本变更摘要

### v1.0.5 → v1.0.6（本稿）

v1.0.5 定义的资金安全 / 可运维骨架在仓库中**已落地**；本版文档对齐代码，并补齐加深项：

1. **私有 WS 事件对账落地**：新增 `PrivateFeed`（`futures.orders` / `positions` / `usertrades`）→ 触发 `Reconciler(trigger=EVENT)`；60s REST 仍为全量兜底。Dry-Run 下 `private_ws_status=DISABLED`。
2. **回测 API + 落库 + 前端**：`POST /api/strategies/{id}/backtest` 共用 `strategy_engine`；结果写入 `strategy_metrics`；StrategyManager 展示最新 PF/回撤并提供「回测」「指标」操作。
3. **auto_size Testnet 核对工具化**：`auto_size_check.py` + `GET /api/trading/auto-size-checklist` + `POST /api/trading/auto-size-probe`；Settings 卡片七可预览 payload。
4. **混沌 / 单测矩阵可跑**：`tests/unit`、`tests/chaos`；无 pytest 时可用 `scripts/smoke_followups.py`。
5. **运维与观测补齐写入文档**：`watchdog.ps1`、`/api/metrics/*`、Ready 含对账/时钟/AI 熔断/私有 WS、TradeLogs 对账与告警页签。
6. **版本号与文件名统一为 v1.0.6**；`main.py` / README / 前端页脚对齐。

### 自 v1.0.5 继承且仍有效（摘要）

- 意图日志先写后发、启动三方对账、无保护窗口 ≤3s、有仓必有止损。
- AI 超时 8s / 连续 3 次熔断 5 分钟 / SL·TP 夹取。
- 行情过期只停开仓；StopMonitor 双通道；`reduceOnly` 强制注入。
- 条件单仅普通条件单；TrailOrder 禁止；无 MCP；本机 `127.0.0.1`。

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

构建可落地的全栈自动化量化交易系统：Web 配置多策略，后台 7×24 盯盘、AI 定性研判、硬风控拦截、自动下单与止损补救。

**第一优先级不是收益，是「任何单点故障都不会造成不可控亏损」。**

### 1.2 核心架构：单通道统一编排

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
│                            │   (OpenAI/DeepSeek)  (硬风控)    (REST)     │
│                            └──────────┴──────────────┴──────────────┘     │
│                                         │                                │
│         ┌───────────────────────────────┼───────────────────┐            │
│         ▼                               ▼                   ▼            │
│   PrivateFeed                      Reconciler           Notifier         │
│   (私有WS事件)                   (BOOT/EVENT/PERIODIC)  (toast/webhook) │
│         └───────────────────────────────┴───────────────────┘            │
│                                         │                                │
│                              SQLite + SharedBus + TimeSync               │
│                              Backtest(engine/report) → strategy_metrics  │
└──────────────────────────────────────────────────────────────────────────┘
                ▲ HTTP 轮询（默认 5s）
                │
         Web 控制台（Vite + React + Ant Design）
```

**职责划分**

| 模块 | 职责 | 是否调用 LLM | v1.0.6 状态 |
| --- | --- | --- | --- |
| `MarketFeed` | 公共 WS；>30s 降级 REST；过期只停开仓 | 否 | 已落地 |
| `StrategyEngine` / `indicators` | 确定性信号；实盘/回测共用 | 否 | 已落地 |
| `StopMonitor` | bus 行情 + REST 双通道；one-shot 本地止损 | 否 | 已落地 |
| `PrivateFeed` | 私有 WS 订单/持仓/成交 → 事件对账 | 否 | **v1.0.6 新增落地** |
| `TradingOrchestrator` | 信号闭环；意图落库；无保护窗口 watchdog | 协调 | 已落地 |
| `OpenAIAgent` | 结构化研判；超时/熔断/夹取 | 是 | 已落地 |
| `RiskGuard` | 固定顺序硬风控 | 否 | 已落地 |
| `GateClient` | 签名 REST；Mock；`auto_size` 保护单 | 否 | 已落地 |
| `Reconciler` | 启动/事件/周期三方对账 | 否 | 已落地 |
| `Notifier` | toast + 日志 + webhook + 日报 | 否 | 已落地 |
| `TimeSync` | 交易所时钟偏移 | 否 | 已落地 |
| `auto_size_check` | 条件单核对清单与 payload 探测 | 否 | **v1.0.6 新增落地** |
| `backtest/*` | 事件回放、上线门槛、落库 metrics | 否 | **v1.0.6 API/UI 补齐** |

**运行要点**

1. 仅用已收盘 K 线算指标；K 线时间以交易所为准。  
2. 开仓：**先写 `order_intents` 再发单**；受理即登记本地止损；交易所保护单确认前受 `max_unprotected_ms`（默认 3000）约束。  
3. 同 `symbol` 交易写加异步锁；止损/平仓/急停不得丢弃。  
4. 对账：**PrivateFeed 事件驱动 + 60s 周期兜底**；启动对账未通过禁止开仓。  
5. Dry-Run：`GateClient` Mock；私有 WS 禁用。  
6. 单实例锁 + `watchdog.ps1` 心跳文件；Kill Switch 持久化。

---

## 2. 技术栈与目录

### 2.1 技术栈

- **后端**：Python 3.11+；FastAPI + Uvicorn（`127.0.0.1`）；SQLite + SQLAlchemy 2.0（`aiosqlite`，WAL）；`gate-ws` + Gate REST；自研 `GateClient`（**无 MCP**）；`openai` SDK；`pandas` / `numpy`。  
- **前端**：Node 20+；Vite + React 19 + TS；Ant Design 6；`lightweight-charts`；Axios；HTTP 轮询。  
- **回测**：与实盘共用 `indicators` / `strategy_engine`；事件回放 + 成本模型。

### 2.2 目录结构（`gate-boot/`）

```
gate-boot/
├── backend/
│   ├── app/
│   │   ├── main.py                 # 生命周期、文件锁、启动对账、watchdog 心跳
│   │   ├── config.py
│   │   ├── database.py             # WAL、列迁移
│   │   ├── models.py               # 含 order_intents / position_stops / …
│   │   ├── schemas.py
│   │   ├── core/
│   │   │   ├── shared_bus.py
│   │   │   ├── indicators.py
│   │   │   ├── strategy_engine.py
│   │   │   ├── market_feed.py      # 公共 WS + REST 降级
│   │   │   ├── private_feed.py     # v1.0.6：私有 WS → 事件对账
│   │   │   ├── stop_monitor.py
│   │   │   ├── trading_orchestrator.py
│   │   │   ├── openai_agent.py
│   │   │   ├── risk_guard.py
│   │   │   ├── gate_client.py
│   │   │   ├── gate_auth.py
│   │   │   ├── gate_api_map.py
│   │   │   ├── reconciler.py
│   │   │   ├── notifier.py
│   │   │   ├── time_sync.py
│   │   │   └── auto_size_check.py  # v1.0.6：核对清单与 payload
│   │   ├── backtest/
│   │   │   ├── engine.py
│   │   │   └── report.py
│   │   └── api/
│   │       ├── strategies.py       # 含 backtest / metrics
│   │       ├── trading.py          # 含 reconcile-runs / alerts / auto-size-*
│   │       ├── settings.py
│   │       └── metrics.py
│   ├── tests/
│   │   ├── unit/
│   │   └── chaos/
│   ├── scripts/
│   │   └── smoke_followups.py      # v1.0.6：无 pytest 时冒烟
│   ├── requirements.txt
│   └── .env.example
├── frontend/src/pages/{Dashboard,StrategyManager,TradeLogs,SystemSettings}.tsx
├── README.md
├── Gate-v1.0.6.md
├── watchdog.ps1
└── start-backend.ps1 / start-frontend.ps1
```

**已删除/禁止再引入**：`local_mcp_client`、MCP SDK、`gate_local_mcp_cmd`、npx 拉包流程。

---

## 3. 数据模型（要点）

表：`strategies`、`positions`、`trade_orders`、`trade_fills`、`audit_logs`、`strategy_runs`、`system_settings`，以及：

| 表 | 用途 |
| --- | --- |
| `order_intents` | 发单前意图；`PENDING/SENT/ACKED/FILLED/FAILED/UNKNOWN` |
| `position_stops` | 本地权威止损；`protection_order_id` / `qty` / `version` |
| `strategy_metrics` | 回测/实盘聚合指标（PF、胜率、回撤等） |
| `alerts` | 告警落库（级别、去重键、投递状态） |
| `reconciliation_runs` | BOOT / EVENT / PERIODIC 对账记录 |

持仓含 `stop_version`。`system_settings` 含风控红线表参数、`ai_timeout_ms`、`max_unprotected_ms`、`alert_webhook_url`、`auto_flatten_on_drift`、`reconcile_ok` 等。

---

## 4. 核心模块规范

### 4.1 `GateClient`

- Dry-Run Mock；Testnet/Live 凭据隔离。  
- 强制平仓路径 `reduceOnly=true`；开仓 `false`。  
- 价格偏离 / min_notional / NaN 校验；429 退避；保护性写优先。  
- 条件单优先 `auto_size=close_long|close_short`，失败可回退指定数量。  
- `health_check`：连通 + `TimeSync` + 合约账户只读探测（Key 权限自检）。

### 4.2 `OpenAIAgent`

- Schema 强制；超时默认 8s；连续 3 次失败熔断 5 分钟。  
- SL 夹取 [1.0, 2.5]，TP 夹取 [1.5, 6.0]。  
- 无 Key：Dry-Run「模拟」；Live 默认 `AI_UNAVAILABLE`。

### 4.3 `RiskGuard` 检查顺序

```
急停 → 对账/行情过期 → 幂等(intent) → 白名单 → 价格合法性
→ 资金费率 → 敞口/杠杆/日单量 → 冷却/日亏/连亏
→ AI 预算/熔断 → 止损距离 → 仓位反算 → 下单
```

拒绝码含：`KILL_SWITCH`、`DUPLICATE_INTENT`、`SYMBOL_NOT_ALLOWED`、`PRICE_INVALID`、`FUNDING_TOO_HIGH`、`EXPOSURE_EXCEEDED`、`DAILY_LOSS_LIMIT`、`COOLDOWN`、`AI_BUDGET_EXHAUSTED`、`DUAL_PLUS_FORBIDDEN`、`STOP_INVALID`、`RECONCILE_REQUIRED`、`MARKET_STALE` 等。

### 4.4 `TradingOrchestrator`

流程：信号 →（可选）AI → RiskGuard → **写意图** → 设杠杆/下单 → **本地止损抢先登记** → 挂保护单 → `position_stops` / `hard_stops` → 事件对账。  
无保护窗口超时：市价平仓 + P0 告警。

### 4.5 `MarketFeed` / `StopMonitor`

- WS 断线 >30s → REST 降级 + 告警。  
- 行情过期：`open_blocked_stale_market=true`（只停开仓）。  
- StopMonitor：bus 价与 REST 标记价取最保守；`one_shot`。

### 4.6 `PrivateFeed`（v1.0.6）

- Testnet/Live 且非 mock：使用 `gate-ws` + API Key 订阅私有频道。  
- 收到订单/持仓/成交更新后 **debounce ≈1s** 触发 `reconciler.run(trigger="EVENT", symbol=…)`。  
- 断线：`private_ws_status=DEGRADED/RECONNECT`，周期对账兜底。  
- Dry-Run：`DISABLED`。

### 4.7 `Reconciler`

- BOOT：启动强制；未通过 → Ready=false。  
- EVENT：私有 WS / 开仓后。  
- PERIODIC：默认 60s。  
- 有仓无止损补挂；孤儿仓告警不自动平；漂移可暂停策略；结果写 `reconciliation_runs`。

### 4.8 `Notifier` / `TimeSync`

- toast + 日志 + 可选 webhook；同类告警静默（默认 300s）。  
- 每日 08:00 权益报告。  
- 时钟偏移 >5s 告警、>30s 拒绝非 Dry-Run 启动；运行中按小时复核。

### 4.9 `auto_size_check`（v1.0.6）

核对项（不得只凭文档，须 Testnet 实测后标记 VERIFIED）：

1. `rule` 语义（多止盈 ≥ / 止损 ≤）  
2. `auto_size` 取值与生效条件  
3. 条件单是否接受 `reduceOnly`  
4. `expiration` 单位与过期行为  
5. 止盈止损可否同时挂  
6. Testnet / Live 字段差异  

---

## 5. API 与前端

### 5.1 REST

| 前缀 | 能力 |
| --- | --- |
| `/api/trading/*` | overview、klines、orders、audit-logs、reconcile-runs、alerts、平仓、kill-switch、**auto-size-checklist / auto-size-probe** |
| `/api/strategies/*` | CRUD、toggle、run-once、**backtest**、**metrics** |
| `/api/runs/{run_id}` | 试运行状态 |
| `/api/settings` | 读写；test-openai；test-gate（含 time_sync / key_permissions） |
| `/api/metrics/*` | positions、latency、ai、reconcile、risk-rejects、strategy/{id} |
| `/health/live` | 存活 + watchdog 触达 |
| `/health/ready` | boot、Gate、time_sync、reconcile、限流、AI 熔断、channels（含 private_ws） |

### 5.2 前端四页（v1.0.6）

1. **Dashboard**：权益/盈亏、敞口、K 线、事件流、持仓（含 `stop_version`）。顶栏：模式、行情、编排、Gate、对账、**私有 WS**、AI 预算/熔断、Kill Switch。  
2. **StrategyManager**：三步表单；每策略 **最新 strategy_metrics**；**回测 / 指标 / 试运行**。  
3. **TradeLogs**：委托 + AI/风控审计 + **对账记录** + **告警**。  
4. **SystemSettings**：模式、风控红线表、AI 预算与超时、Gate 限流、供应商与 Key、告警 webhook、**auto_size 核对卡片**；切 Live 需 `CONFIRM LIVE`。

---

## 6. 运行边界

1. 单账户、仅 Gate；现货 + USDT 永续；本机免登录；禁止 `bind_host=0.0.0.0`。  
2. 出网：Gate REST/WS、AI `base_url`、告警 webhook。  
3. 锁：`%LOCALAPPDATA%/gate-ai-trader/instance.lock`；心跳：`watchdog.heartbeat`；脚本：`watchdog.ps1`。  
4. Live 门槛：health_check（时钟 + Key）+ 对账通过 + `CONFIRM LIVE`；默认不开仓直至启策略。  
5. 不实现：多用户登录、公网暴露、后端推前端 WS、MCP、邮件/Telegram 账号体系。

---

## 7. 订单 / 持仓 / 对账（资金安全）

### 7.1 订单状态机

意图 / 订单：`PENDING/CREATED` → `SENT` → `ACKED` → `PARTIAL` → `FILLED` / `CANCELED` / `REJECTED` / `UNKNOWN`（未知须对账，禁止盲目重报）。

### 7.2 撮合与类型

开仓限价 GTC + 本地超时撤单；市价/平仓/止损 IOC；FOK/POC 禁用；市价受 `max_slippage_pct` 保护。

### 7.3 保护单与无保护窗口

| 约束 | 默认 |
| --- | --- |
| 最大无保护时间 | `max_unprotected_ms=3000` |
| 覆盖 | 受理即登记本地止损 |
| 超时 | 市价平仓 + 告警 |
| 数量 | 优先 `auto_size`；否则 `stop_version++` 撤旧挂新 |

### 7.4 资金费

缓存 ≤60s 且不跨结算点；`|funding_rate| > funding_rate_max` 拒开。

---

## 8. 资金安全与灾难恢复

| 场景 | 预期行为 |
| --- | --- |
| 进程崩溃（有持仓） | 交易所保护单仍在；重启 BOOT 对账，未通过禁开仓 |
| 订单已发未记本地 | 意图日志已有；按 `client_order_id` 查真实状态 |
| 断网 | 交易所保护单兜底；恢复后对账 |
| 429 | 保护性优先；订单 `UNKNOWN` 交对账 |
| 有仓无止损 | 立即补挂 + P0 |
| 孤儿仓 | 告警，不自动平 |
| 连亏 / 日亏 | 策略冷却 / 账户熔断 |
| Kill Switch | 持久化，重启仍生效 |

**恢复顺序**：读锁 → 时钟 → 拉持仓/挂单 → 比对意图 → 修复止损 → 通过才允许开仓。

---

## 9. Gate API 对齐

### 9.1 `price_type`（仅普通条件单）

| 业务枚举 | 条件单整数 | TrailOrder（禁止） |
| --- | --- | --- |
| LAST | 0 | 1 |
| MARK | 1 | 3 |
| INDEX | 2 | 2 |

入口：`to_price_type(CONDITIONAL, …)`；`TRAIL` → `FEATURE_DISABLED`。

### 9.2 写入限流默认

| 操作 | 默认配置 |
| --- | --- |
| 下单/改单 | `gate_write_min_interval_ms=20` |
| 撤单 | `gate_cancel_min_interval_ms=10` |

### 9.3 持仓 / 保证金

`single`/`dual` 支持；`dual_plus` 禁新开；`pos_margin_mode` 显式 `cross`/`isolated`。

### 9.4 auto_size 探测 API（v1.0.6）

- `GET /api/trading/auto-size-checklist`  
- `POST /api/trading/auto-size-probe`：`dry_run_only=true` 仅预览；Testnet 可 `dry_run_only=false` 真实挂条件单探测（**禁止 Live**）。

---

## 10. 风控参数表

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `risk_per_trade_pct` | 1.0% | 单笔风险 |
| `max_exposure_multiple` | 3x | 名义敞口 / 权益 |
| `max_leverage` | 5x | 杠杆上限 |
| `max_open_positions` | 2～3 | 同时持仓数（配置项） |
| `max_price_deviation_pct` | 1.0% | 限价偏离 |
| `max_slippage_pct` | 0.5% | 市价滑点 |
| `min_stop_distance_pct` | 0.3% | 最小止损距离 |
| `max_stop_distance_pct` | 5.0% | 最大止损距离 |
| `daily_loss_limit_pct` | 5% | 账户日亏 |
| `strategy_daily_loss_pct` | 3% | 单策略日亏 |
| `consecutive_loss_pause_*` | 4 笔 / 4h | 连亏冷却 |
| `max_orders_per_day` | 100 | 日单量 |
| `max_unprotected_ms` | 3000 | 无保护窗口 |
| `funding_rate_max` | 0.1%/8h | 资金费拒开 |
| `margin_ratio_warn` / `reduce` | 300% / 150% | 保证金告警/减仓 |
| `ai_timeout_ms` | 8000 | AI 超时 |

Settings 可调；**只能收紧，不得放宽超过硬上限**（实现上应持续守住此原则）。

---

## 11. 回测与评估

- 共用 `strategy_engine` / `indicators`；禁止第二套信号实现。  
- 成本：手续费 bps + 滑点 bps；walk-forward ≥3 折；训练/样本外 70/30。  
- 上线门槛建议：样本外 PF>1.2、回撤<20%、交易数≥30、手续费×1.5 仍为正。  
- **落地**：`POST /api/strategies/{id}/backtest` → `strategy_metrics`（`source=BACKTEST`）→ 前端列表展示。  
- 无足够 K 线时，后端可用合成趋势序列做 Dry-Run 演示（不得当作真实样本外依据）。

---

## 12. 告警与运维

### 12.1 告警事件

| 事件 | 级别 | 来源 |
| --- | --- | --- |
| 进程心跳丢失 | P0 | watchdog |
| WS 断线 >30s | P1 | MarketFeed |
| 私有 WS 断线 | P1 | PrivateFeed |
| 对账漂移 / 有仓无止损 / 孤儿仓 | P0 | Reconciler |
| 无保护窗口超时 | P0 | Orchestrator |
| AI 熔断 | P2 | OpenAIAgent |
| 429 频发 | P2 | GateClient |
| 时间偏移 >5s | P2 | TimeSync |
| 每日权益报告 | P2 | Notifier |

### 12.2 运维

- `watchdog.ps1`：读 `watchdog.heartbeat`，>60s 重启后端。  
- 日志关键路径带 `client_order_id`。  
- 每周演练：断网、杀进程、手动平仓、对账恢复。

---

## 13. 测试矩阵

| 场景 | 落地方式（v1.0.6） | 通过标准 |
| --- | --- | --- |
| 429 | chaos：计数/退避概念 + GateClient 路径 | 不盲目重报 |
| WS 断线 / 行情过期 | chaos：`open_blocked_stale_market`；Stop 仍注册 | 只停开仓 |
| 部分成交版本号 | chaos：`HardStop.version++` | 止损数量同步 |
| 重复回报幂等 | chaos：bus dedupe | 只处理一次 |
| 时钟偏移 | chaos + TimeSync CRITICAL | 拒启或告警 |
| AI 熔断 | chaos：连续 3 次 trip | 5 分钟不可用 |
| 保护单优先级 | chaos：WriteRequest 排序 | 保护性优先 |
| 上线门槛形状 | chaos + backtest report | gate checks 结构正确 |
| 冒烟一键 | `scripts/smoke_followups.py` | unit+chaos+API |

> 崩溃重启 / 保护单过期 / 真实 429 Mock 全链路仍建议在 Testnet 手工或后续 CI 加深。

---

## 14. 验收要点（v1.0.6）

1. 无 Key：Mock + Dry-Run 闭环；模拟 AI 标记「模拟」。  
2. 无 MCP / 无 npx。  
3. 意图先写后发；Ready 含对账与时钟；急停持久化。  
4. Dry-Run 下 `private_ws_status=DISABLED`；Testnet 配 Key 后可 CONNECTING/CONNECTED。  
5. 回测 API 可写 `strategy_metrics`；策略页可见 PF/回撤。  
6. auto_size checklist / probe 可用；Live 禁止真实 probe。  
7. `/api/metrics/*`、对账/告警页签、watchdog 心跳文件存在。  
8. 服务仅听 `127.0.0.1`。

---

## 15. 实现落地对照（相对 v1.0.5 需求）

| v1.0.5 能力 | v1.0.6 代码状态 |
| --- | --- |
| 意图日志 / 无保护窗口 | ✅ Orchestrator + `order_intents` |
| 启动/周期对账 | ✅ `reconciler.py` |
| 事件驱动对账 | ✅ `private_feed.py` + EVENT |
| StopMonitor 双通道 | ✅ |
| AI 超时/熔断/夹取 | ✅ |
| RiskGuard 顺序与红线参数 | ✅（Settings 可配） |
| metrics / notifier / time_sync / watchdog | ✅ |
| 回测共用代码 + 落库 + UI | ✅ |
| auto_size 核对工具 | ✅ checklist + probe |
| 混沌矩阵自动化 | ✅ 核心用例 + smoke；全链路 Testnet 仍可加深 |
| 保证金率实时强制减仓监控 | ⚠️ 参数已入模；实盘轮询监控可继续加深 |
| 「只能收紧不能放宽」硬上限强制 | ⚠️ 文档约束；Settings 校验可继续加强 |

---

## 16. 迁移与开箱

1. 自 v1.0.4/1.0.5 代码升级：跑 `init_db` 列迁移；重启后端。  
2. Windows：`start-backend.ps1` / `start-frontend.ps1`；可选任务计划注册 `watchdog.ps1`。  
3. README：本机绑定、Dry-Run 默认、AI 表、Live 确认、Key 权限（只开合约、禁提现、IP 白名单）、告警、灾难演练、回测与 auto_size API。  
4. 冒烟：`cd backend && .\.venv\Scripts\python scripts\smoke_followups.py`。

---

## 附：上线三阶段（建议）

| 阶段 | 时长 | 资金 | 门槛 |
| --- | --- | --- | --- |
| 纸面 / Dry-Run | 2 周 | 0 | 信号与人工判断一致率 >80% |
| Testnet | 2 周 | 测试币 | 连续 7 天无 P0；对账零漂移；**auto_size 清单全部 VERIFIED**；私有 WS 稳定 |
| Live 小资金 | 4 周 | 500U，风险 0.5% | 实盘 PF > 1.0，最大回撤 <10% |
| 加资金 | — | 逐步 | 每阶段回撤与执行偏差达标后再加 |

**任何阶段出现「有仓无止损」或「对账漂移」，立刻回退一级重来。**
