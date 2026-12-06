# 产品与技术需求文档（PRD）：智能体量化交易系统（Gate 直连 · 单通道编排）

**版本：v1.0.4（相对 v1.0.3 架构重写稿）**  
**修订日期：2026-12-05**  
**文件名保留：`Gate-v1.0.3.md`（内容已升级为 v1.0.4）**

## 版本变更摘要

### v1.0.3 → v1.0.4（本稿）

1. **取消快慢双通道**：不再区分 Fast Path / Slow Path；改为**单进程统一交易编排**（行情 → 指标/策略 → AI → 风控 → 下单）。
2. **移除 Gate Local MCP / `gate-local-mcp` / stdio 子进程**：交易与账户能力改为应用内 **`GateClient`**，直接调用 Gate REST + WebSocket。
3. **移除 MCP 供应链校验、工具白名单、npx 拉取适配器**等相关需求。
4. 保留并收拢：本机免登录、Dry-Run/Testnet/Live、AI（OpenAI/DeepSeek）、硬风控、条件单映射、限流、持仓模式、资金费动态周期、保护单 `expiration`、HTTP 轮询前端。

### 自 v1.0.3 继承的业务约束（仍有效）

1. 条件单仅普通条件单/计划委托；TrailOrder 禁止。
2. Gate 写入限流：令牌桶/最小间隔、429 退避、保护性平仓优先。
3. 不支持 `dual_plus`；`pos_margin_mode` 显式记录。
4. `funding_interval` 可能动态变化，缓存不得跨结算点。
5. AI 供应商：`openai` | `deepseek`（默认模型分别为 `gpt-4o-mini` / `deepseek-reasoner`）。
6. 本机 `127.0.0.1`、免登录、Windows 首选；前端仅 HTTP 轮询。

---

## 1. 项目概述与核心架构

### 1.1 目标

构建可落地的全栈自动化量化交易系统：Web 配置多策略，后台 7×24 盯盘、AI 定性研判、硬风控拦截、自动下单与止损补救。解决「全靠大模型下单 → 延迟高、费 Token、易幻觉」的问题——**指标与风控必须确定性代码执行，AI 只做过滤与止盈止损微调**。

### 1.2 核心架构：单通道统一编排

单一后端进程内完成行情感知、策略信号、AI 研判、风控与 Gate 执行，用内存状态总线共享最新价、K 线、止损线与运行指标。

```
┌──────────────────────────────────────────────────────────────────────────┐
│                     Trading Runtime（单进程统一编排）                        │
│                                                                          │
│  MarketFeed ──▶ Indicators / StrategyEngine ──▶ EventQueue               │
│  (gate-ws 或 Mock)         │                        │                    │
│                            │                        ▼                    │
│                     StopMonitor              TradingOrchestrator         │
│                   (本地只减仓补救)                    │                    │
│                            │         ┌──────────────┼──────────────┐     │
│                            │         ▼              ▼              ▼     │
│                            │      AI Agent      RiskGuard     GateClient │
│                            │   (OpenAI/DeepSeek)  (硬风控)    (REST/WS)   │
│                            └──────────┴──────────────┴──────────────┘     │
│                                         │                                │
│                                         ▼                                │
│                              SQLite + SharedStateBus                     │
└──────────────────────────────────────────────────────────────────────────┘
                ▲ HTTP 轮询（默认 5s）
                │
         Web 控制台（Vite + React + Ant Design）
```

**职责划分**

| 模块 | 职责 | 是否调用 LLM |
| --- | --- | --- |
| `MarketFeed` | 订阅 Gate 公共 WS 或 Mock 行情；合成已收盘 K 线 | 否 |
| `StrategyEngine` | 确定性信号（EMA/RSI/网格/自定义规则） | 否 |
| `StopMonitor` | 比对 `hard_stops`，触发只减仓市价补救 | 否 |
| `TradingOrchestrator` | 消费信号/手动试运行；串行化同 symbol 交易写 | 协调 |
| `OpenAIAgent` | 结构化 JSON 研判（可关；可降级） | 是 |
| `RiskGuard` | 急停/白名单/冷却/仓位反算/`dual_plus` 拒绝等 | 否 |
| `GateClient` | 余额/持仓/资金费/杠杆/下单/条件单/撤单/对账 | 否 |

**运行要点**

1. 仅用**已收盘 K 线**算指标，避免信号闪烁。
2. Live 开仓须先挂上交易所原生止损（普通条件单）；本地 `StopMonitor` 只做补救，不承诺成交延迟。
3. 同 `symbol` 交易写操作加异步锁；开仓信号可合并去重，止损/平仓/急停不得丢弃。
4. 订单/持仓：**私有 WS 加速（若可用）+ 周期 REST 对账（默认 60s）为权威**。
5. Dry-Run：`GateClient` 走进程内 Mock，不访问真实下单接口。

---

## 2. 技术栈与目录

### 2.1 技术栈

- **后端（Python 3.11+）**
  - FastAPI + Uvicorn（仅绑 `127.0.0.1`）
  - SQLite + SQLAlchemy 2.0（`aiosqlite`）
  - 行情：`gate-ws`（唯一实时行情事实源）；市场元数据/REST 辅助：`ccxt` 或 Gate 官方 REST
  - 交易执行：自研 `GateClient`（httpx/官方 REST + 可选私有 WS），**无 MCP**
  - AI：`openai` SDK（`base_url` 兼容 OpenAI / DeepSeek）
  - 计算：`pandas`、`numpy`
- **前端（Node.js 20+）**
  - Vite 8 + React 19 + TypeScript
  - Ant Design 6、`lightweight-charts`、Axios

### 2.2 目录结构（落盘仓库根，如 `gate-boot/`）

```
gate-boot/
├── backend/
│   ├── app/
│   │   ├── main.py                 # 启动、生命周期、本机 CORS、文件锁
│   │   ├── config.py
│   │   ├── database.py
│   │   ├── models.py
│   │   ├── schemas.py
│   │   ├── core/
│   │   │   ├── shared_bus.py       # 最新价、K 线、hard_stops、队列、心跳
│   │   │   ├── indicators.py
│   │   │   ├── strategy_engine.py
│   │   │   ├── market_feed.py      # WS / Mock 行情
│   │   │   ├── stop_monitor.py     # 本地止损补救
│   │   │   ├── trading_orchestrator.py
│   │   │   ├── openai_agent.py     # OpenAI / DeepSeek
│   │   │   ├── risk_guard.py
│   │   │   ├── gate_client.py      # Gate REST/WS 直连（含限流、Mock）
│   │   │   └── gate_api_map.py     # price_type 等映射
│   │   └── api/
│   │       ├── strategies.py
│   │       ├── trading.py
│   │       └── settings.py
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

表：`strategies`、`positions`、`trade_orders`、`trade_fills`、`audit_logs`、`strategy_runs`、`system_settings`。

相对旧稿变更：

- **删除** settings 中：`gate_local_mcp_cmd`、`mcp_approved_sha256`、`mcp_approved_version`、`mcp_supply_chain_status`。
- **保留/使用**：`execution_mode`、`mock_market`、`kill_switch`、风控阈值、AI 预算、`ai_provider` / `openai_*`、Gate testnet/live 密钥与 base_url、写入限流字段、资金费策略字段。
- `audit_logs.ai_source`：`OpenAI` / `DeepSeek` / 本地规则 / 模拟。
- 策略字段同前：`enable_ai_filter`、`target_leverage`、触发价类型、`protection_expiration_seconds` 等。
- 持仓：`position_mode`、`pos_margin_mode`、保护单与 `protection_expiration`。

预置 2 条示例策略（不含 `GRID_DYNAMIC`）；默认 `execution_mode=DRY_RUN`、`mock_market=true`、`ai_provider=openai`。

---

## 4. 核心模块规范

### 4.1 `GateClient`（`core/gate_client.py`）

- Dry-Run：进程内 Mock 余额/持仓/成交；不得触达真实下单。
- Testnet/Live：使用对应 base_url 与密钥；测试网与实盘凭据不得混用。
- 能力：查余额/持仓/订单成交、市场元数据、资金费、设置杠杆、限价/市价开仓、只减仓平仓、普通条件止损止盈、撤单；**禁止** TrailOrder、自动改持仓模式、提现/划转。
- 所有 `price_type` / `position_mode` / `pos_margin_mode` / TIF 经 `gate_api_map.py` 转换。
- 写入路径：令牌桶（`gate_write_min_interval_ms` / `gate_cancel_min_interval_ms`）、429 指数退避最多 2 次、保护性请求优先；耗尽则订单 `UNKNOWN` 并对账。
- `health_check()`：校验密钥配置、REST 连通、抽样只读查询（市场/余额）；失败则 Live Ready=false。

### 4.2 AI 研判器（`core/openai_agent.py`）

- `ai_provider`：`openai` | `deepseek`；DeepSeek 预设 `https://api.deepseek.com/v1` + `deepseek-reasoner`。
- 强制 `AgentDecisionSchema`（`approve` / `confidence` / `adjusted_sl_atr` / `adjusted_tp_atr` / `reasoning`）；不得因供应商放宽 Schema。
- AI 不可生成数量、杠杆、交易对、方向；最终方向来自策略，数量来自 RiskGuard。
- 无 Key：Dry-Run 可标记「模拟」；Live 默认 `AI_UNAVAILABLE` 拒开仓（除非显式本地规则降级）。

### 4.3 RiskGuard

至少：急停、`client_order_id` 幂等、白名单、日亏熔断、持仓数、冷却、止损合法性与仓位反算；拒绝 `dual_plus`；杠杆设置失败拒单（`LEVERAGE_SET_FAILED`）。

### 4.4 TradingOrchestrator

- 消费策略信号、定时巡检、`run-once`（只分析，任何模式不得真实下单）。
- 流程：指标快照 →（可选）AI → RiskGuard → `GateClient` 设杠杆/下单/挂保护单 → 注册 `hard_stops`。
- AI 账户级限流与日预算；预算耗尽 `BLOCK_OPEN`。
- 周期对账：余额、持仓、挂单、保护单、`funding_*`、`expiration`。

### 4.5 MarketFeed / StopMonitor

- Mock 与 Gate WS 可切换；Testnet/Live 拒绝 `mock_market=true` 的交易写。
- 行情过期（默认 3000ms）停止新开仓。
- 止损与手动平仓互斥；只减仓，禁止平仓失败时反向开仓。

---

## 5. API 与前端

### 5.1 REST

- `/api/trading/*`：overview、klines、orders、audit-logs、平仓、kill-switch  
- `/api/strategies/*`：CRUD、toggle、run-once；`GET /api/runs/{run_id}`  
- `/api/settings`：读写；`POST /api/settings/test-openai`（测当前 AI）；`POST /api/settings/test-gate`（测 Gate 连通，**替代原 test-mcp**）  
- `/health/live`、`/health/ready`（含 boot 阶段、Gate 连通、对账、限流状态；**无 MCP 字段**）

### 5.2 前端四页

1. **Dashboard**：权益/盈亏、策略数、拦截数、敞口、K 线、事件流（HTTP 轮询）、持仓表（含持仓/保证金模式）。顶栏：模式、行情源、编排心跳、Gate 状态、AI 预算、Kill Switch。  
2. **StrategyManager**：三步表单；`GRID_DYNAMIC` 仅 Dry-Run/Testnet。  
3. **TradeLogs**：委托流水 + AI/风控审计。  
4. **SystemSettings**：模式与行情、风控红线、AI 预算、Gate 限流、**AI 供应商 + Gate Key**（不再配置 MCP 路径/哈希）。切 Live 需输入 `CONFIRM LIVE`。

文案中「慢路径 MCP / OpenAI 通道灯」改为「编排器 / Gate / AI」状态。

---

## 6. 运行边界

1. 单账户、仅 Gate；现货 + USDT 永续；本机免登录；`bind_host` 禁止 `0.0.0.0`。  
2. 出网：Gate REST/WS、用户配置的 AI `base_url`。  
3. 单实例文件锁（`%LOCALAPPDATA%/gate-ai-trader/instance.lock`）。  
4. Live 门槛：Gate `health_check` 通过、风控与预算已配置、二次确认；启动后默认不开仓直至用户启策略。  
5. `CUSTOM_RULE` 保存时校验；现货禁止 `SHORT`。  
6. 不实现：登录/多用户、公网暴露、邮件/Telegram、后端→前端推送 WS、MCP。

---

## 7. 订单 / 持仓 / 对账（摘要）

- 订单状态机：`CREATED` → … → `FILLED` / `CANCELED` / `REJECTED` / `UNKNOWN` 等；超时未知须对账，禁止盲目重报。  
- 开仓限价 GTC + 本地超时撤单；市价/平仓/止损补救 IOC；FOK/POC 首版禁用。  
- 保护单带 `expiration`（触发等待超时）；过期且仓未平 → `RECONCILIATION_REQUIRED`。  
- 资金费：开仓前读 `funding_rate` / `funding_interval` / `funding_next_apply`；缓存 ≤60s 且不跨结算点。

---

## 8. Gate API 对齐（原第 16 节，无工具白名单）

### 8.1 `price_type`（仅普通条件单）

| 业务枚举 | 条件单整数 | TrailOrder（禁止） |
| --- | --- | --- |
| LAST | 0 | 1 |
| MARK | 1 | 3 |
| INDEX | 2 | 2 |

`to_price_type(CONDITIONAL, …)` 唯一入口；`TRAIL` 抛 `FEATURE_DISABLED`。

### 8.2 写入限流默认

| 操作 | Gate 上限 | 默认配置 |
| --- | --- | --- |
| 下单/改单 | 100 r/s | `gate_write_min_interval_ms=20`（≤50 r/s） |
| 撤单 | 200 r/s | `gate_cancel_min_interval_ms=10`（≤100 r/s） |

### 8.3 持仓 / 保证金

- `position_mode`：`single`/`dual` 支持；`dual_plus` 禁新开仓。  
- `pos_margin_mode`：`cross`/`isolated`；禁止用 `leverage==0` 推断。

---

## 9. 验收要点

1. 无 Key 启动：Mock 行情 + Dry-Run 闭环；模拟 AI 不得冒充 OpenAI/DeepSeek。  
2. 无 MCP 进程、无 npx 拉 `gate-local-mcp`。  
3. 单通道：信号→AI→风控→`GateClient` 可审计；急停持久化。  
4. `test-gate` / Ready 反映 Gate 连通，而非 MCP 供应链状态。  
5. DeepSeek / OpenAI 切换、Schema 失败降级、限流与 `dual_plus` 拒绝、资金费缓存不跨结算点、保护单过期对账。  
6. 服务仅听 `127.0.0.1`。

---

## 10. 给实现的迁移说明（相对旧代码骨架）

若仓库仍残留双通道/MCP 实现，应按本 PRD 迁移：

1. 删除 `local_mcp_client` 与 MCP 依赖；新增/补齐 `gate_client.py`。  
2. 用 `market_feed` + `trading_orchestrator` + `stop_monitor` 替换 `fast_watcher` / `slow_orchestrator` 的双通道叙事（可重构合并）。  
3. Settings/API/UI 去掉 MCP 配置，改为 `test-gate`。  
4. README 删除 MCP 供应链与 npx 专节，改为 Gate API Key 配置说明。

---

## 11. 开箱与文档

- Windows：`start-backend.ps1` / `start-frontend.ps1`。  
- README：本机绑定、Dry-Run 默认、AI 供应商表、Live 确认步骤、Gate 密钥轮换建议。  
- 代码禁止核心路径 `# TODO` 占位；无 Key 可演示。
