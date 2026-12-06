

# 产品与技术需求文档（PRD）：基于双通道混合架构与 Gate Local MCP 的智能体量化交易系统

## 1. 项目概述与核心架构

### 1.1 项目背景与目标

构建一套可落地的全栈自动化量化交易系统，解决传统大模型交易机器人“响应延迟高、Token 消耗大、易产生幻觉违规下单”的痛点。系统支持用户在 Web 端自定义多套交易策略，由后台实现 **7×24 小时无人值守自动盯盘、智能体研判、硬风控拦截、自动下单与异常抢跑平仓**。

### 1.2 核心架构：快慢双通道分离（Fast-Slow Path Separation）

系统采用内存共享状态总线（`SharedStateBus`）连接两个异步运行通道，实现职责彻底分离：

Plaintext

```
                  ┌──────────────────────────────────────────────────┐
                  │          慢路径：智能体大脑与标准化执行层          │
                  │       (分钟级 / 事件唤醒 · 延迟容忍 1~5 秒)        │
                  │                                                  │
   [策略信号触发] ──▶  OpenAI 智能体 (Structured Outputs JSON 研判)   │
   [剧烈波动报警] ──┘         │                                       │
                             ▼                                       │
                   RiskGuard (硬编码风控守门员)                       │
                             │                                       │
                             ▼                                       │
               GateLocalMCPClient (本地 stdio 进程)                  │
         (查余额/查真实持仓/查资金费率/带交易所保护单下单/60s对账)       │
                  └──────────┬───────────────────────────────────────┘
                             │ (写入 hard_stops / 60s 双向持仓同步)
                             ▼
┌─────────────────────────────────────────────────────────────────────────────────┐
│                       快路径：毫秒级本地感知与补救守护层                          │
│                    (毫秒级实时流 · 零 LLM 推理开销)                               │
│                                                                                 │
│  Gate WebSocket / 仿真行情流 ──▶ 内存环形缓冲区 (RingBuffer)                      │
│  (实时 Ticker / 合成 K 线)          │                                            │
│                                    ├──▶ 确定性指标计算 (EMA / ATR / RSI / BOLL)  │
│                                    ├──▶ 事件驱动筛选器 (满足策略条件投递 Queue)    │
│                                    └──▶ 本地止损监控 (触发后发起只减仓平仓补救)     │
└─────────────────────────────────────────────────────────────────────────────────┘
```

1. **快路径（Fast Path）**：

   - 基于 Gate WebSocket SDK `gate-ws` 异步订阅实时行情（支持无网络/无密钥时自动切换为内置仿真正态随机游走行情流 `mock_market=True`）；`ccxt` 用于市场元数据/REST 能力，不作为第二个并行行情事实源。

   - 仅基于**已收盘的完整 K 线**计算技术指标，避免未收盘 K 线造成信号闪烁。

   - 实时比对最新价与内存 `hard_stops` 止损线。Live 持仓必须先有交易所原生止损保护；本地检测触发时可发起只减仓平仓补救，不经过大模型。百毫秒级只作为本地判定/发起请求的目标，不承诺成交延迟。

   - 仅当满足策略触发条件或出现剧烈波动时，向 `asyncio.Queue` 投递压缩后的 `MarketEvent` 唤醒慢路径。

2. **慢路径（Slow Path）**：

   - 平时挂起等待队列事件（零 CPU 与 Token 浪费），支持前端手动触发单次试运行。

   - 被唤醒后按 `symbol` 加异步锁防抖（防止剧烈波动时积压重复推理）。

   - 通过 **`gate-local-mcp`**（本地 `stdio` 子进程模式，环境变量隔离密钥）获取真实账户余额、持仓与合约资金费率，交由 **OpenAI**（使用 Pydantic Schema 强制输出 JSON）做定性过滤与止盈止损参数微调。

   - 经 **`RiskGuard`** 校验并反算安全仓位后，调用 `gate-local-mcp` 下单，并将新仓位的止损线注册回快路径内存总线。

   - 后台每 60 秒通过 `gate-local-mcp` 拉取一次交易所真实持仓覆盖内存状态，防止快慢路径状态脑裂。

## 2. 技术栈与项目目录规范

### 2.1 技术栈选型

- **后端（Python 3.11+ & Node.js Runtime）**：

  - Web 框架：FastAPI + Uvicorn

  - 数据库：SQLite + SQLAlchemy 2.0（异步 `aiosqlite`，开箱即用）

  - 市场元数据与 REST：`ccxt`；快路径实时行情：Gate WebSocket Python SDK `gate-ws`，作为唯一实时行情事实源

  - WebSocket:  使用 gate-ws ( Gate WebSocket Python SDK)

  - 慢路径 MCP：`mcp` 官方 Python SDK（`stdio_client`）+ 本地 **`gate-local-mcp`**

  - AI 推理：`openai` 官方 Python SDK（支持自定义 `base_url` 与模型切换）

  - 科学计算：`pandas`、`numpy`

- **前端（Node.js 20+）**：

  - 构建与框架：Vite 8 + React 19 + TypeScript

  - UI 组件库：Ant Design 6（`antd` + `@ant-design/icons`）

  - 图表：`lightweight-charts`（实时 K 线与买卖点标记）+ `@ant-design/plots`

  - 网络请求：Axios

### 2.2 Monorepo 目录结构

严格按以下目录结构生成完整可运行代码：

Plaintext

```
gate-ai-trader/
├── backend/
│   ├── app/
│   │   ├── main.py                  # FastAPI 启动入口、生命周期钩子（拉起快慢双通道协程）、CORS
│   │   ├── config.py                # 环境变量与默认配置加载
│   │   ├── database.py              # SQLite 异步引擎、Session 工厂、初始化默认配置
│   │   ├── models.py                # ORM 数据表（Strategy, Position, TradeOrder, AuditLog, SystemSetting）
│   │   ├── schemas.py               # Pydantic 接口入参/出参模型 & OpenAI 结构化决策输出模型
│   │   ├── core/
│   │   │   ├── shared_bus.py        # 内存共享总线（latest_prices, hard_stops, locks, event_queue, 双通道状态指标）
│   │   │   ├── indicators.py        # 确定性技术指标引擎（EMA、ATR、RSI、布林带、成交量均线）
│   │   │   ├── strategy_engine.py   # 多策略解析与信号匹配器（趋势回调/RSI反转/动态网格/自定义规则）
│   │   │   ├── fast_watcher.py      # 快路径：实时行情接入、仿真行情回退、信号筛选唤醒、硬止损抢跑平仓
│   │   │   ├── local_mcp_client.py  # 慢路径：gate-local-mcp stdio 会话管理、工具发现、账户/行情/下单封装
│   │   │   ├── openai_agent.py      # OpenAI 智能体研判器（含未配置 Key 时的规则降级兜底）
│   │   │   ├── risk_guard.py        # 硬编码风控守门员（急停/熔断/白名单/冷却期/仓位反算/幂等校验）
│   │   │   └── slow_orchestrator.py # 慢路径主循环：消费事件队列 + 定时兜底巡检 + 60秒持仓对账
│   │   └── api/
│   │       ├── strategies.py        # 策略 CRUD、启停开关、手动触发单次闭环试运行
│   │       ├── trading.py           # 控制台聚合统计、持仓查询与手动平仓、成交流水、AI 审计日志、全局急停
│   │       └── settings.py          # 全局风控阈值、Dry-Run/Live 切换、gate-local-mcp 与 OpenAI 连通性探测
│   ├── requirements.txt
│   └── .env.example
├── frontend/
│   ├── src/
│   │   ├── api/                     # Axios 实例与模块化 API 调用封装
│   │   ├── components/              # 状态指示灯、决策 JSON 详情抽屉/弹窗、全局急停确认组件
│   │   ├── pages/
│   │   │   ├── Dashboard.tsx        # 交易总览与双通道实时监控台
│   │   │   ├── StrategyManager.tsx  # 自定义策略管理中心（含动态参数与自定义规则构建器）
│   │   │   ├── TradeLogs.tsx        # 成交流水与 AI 研判/风控拦截审计日志
│   │   │   └── SystemSettings.tsx   # 全局风控红线与 gate-local-mcp / OpenAI 配置页
│   │   ├── App.tsx                  # Ant Design 侧边固定导航 + 顶部双通道状态栏
│   │   └── main.tsx
│   ├── package.json
│   └── vite.config.ts               # 配置 /api 反向代理至 http://127.0.0.1:8000
└── README.md                        # gate-local-mcp 环境依赖说明与前后端一键启动指南
```

## 3. 数据库表结构设计（`models.py`）

1. **`strategies`（策略配置表）**：

   - `id`: Integer PK

   - `name`: String（策略名称，如“BTC 15m 趋势回调”）

   - `strategy_type`: String（枚举：`EMA_PULLBACK` | `RSI_REVERSAL` | `GRID_DYNAMIC` | `CUSTOM_RULE`）

   - `market_type`: String（`spot` | `futures`，默认 `futures`）

   - `symbol`: String（交易对，如 `BTC_USDT`）

   - `timeframe`: String（K 线周期：`5m` | `15m` | `1h` | `4h`）

   - `params_json`: JSON（动态策略参数，如 `{"ema_fast": 20, "ema_slow": 50, "atr_period": 14, "sl_atr_mult": 1.5, "tp_atr_mult": 2.5}` 或自定义条件列表）

   - `enable_ai_filter`: Boolean（是否启用 OpenAI 二次定性研判，默认 `True`）

   - `ai_min_interval_seconds`: Integer（同一交易对跨策略的 AI 最小调用间隔，默认 `60` 秒；策略可设置更长间隔，不可低于全局下限）；`ai_daily_call_limit`、`ai_daily_token_limit`、`ai_daily_cost_limit_usd`（策略级预算，不能超过账户预算）

   - `stop_trigger_price_type`、`take_profit_trigger_price_type`: String（期货必填，使用交易所支持的 `LAST` / `MARK` / `INDEX` 枚举；现货仅允许交易所实际支持的类型，不得依赖隐式默认值）

   - `custom_prompt`: Text（用户自定义的给 OpenAI 的补充分析要求）

   - `risk_per_trade_pct`: Decimal（单笔最大亏损占总权益比例，默认 `0.01`）

   - `status`: String（`RUNNING` | `PAUSED` | `ERROR`）

   - `total_trades`: Integer, `win_trades`: Integer, `realized_pnl`: Decimal

   - `last_run_at`: DateTime, `created_at`: DateTime

2. **`positions`（当前活跃持仓表）**：

   - `id`: Integer PK, `strategy_id`: Integer FK, `symbol`: String, `market_type`: String

   - `side`: String（`LONG` | `SHORT`）, `quantity`: Decimal, `entry_price`: Decimal

   - `stop_loss_price`: Decimal, `take_profit_price`: Decimal

   - `execution_mode`: String（`DRY_RUN` | `TESTNET` | `LIVE`）, `opened_at`: DateTime

3. **`trade_orders`（成交与委托流水表）**：

   - `id`: Integer PK, `client_order_id`: String Unique（幂等防重入键）

   - `strategy_id`: Integer FK, `symbol`: String, `side`: String（`BUY` | `SELL`）

   - `exec_channel`: String（`SLOW_MCP` 正常下单 | `FAST_WS_STOP` 快路径硬止损抢跑 | `MANUAL_CLOSE` 手动平仓）

   - `quantity`: Decimal, `price`: Decimal, `stop_loss`: Decimal, `take_profit`: Decimal

   - `realized_pnl`: Decimal, `execution_mode`: String（`DRY_RUN` | `TESTNET` | `LIVE`）, `status`: String（状态流转见第 9 节）

   - `created_at`: DateTime

4. **`audit_logs`（全链路决策与风控审计日志表）**：

   - `id`: Integer PK, `strategy_id`: Integer, `symbol`: String, `trigger_source`: String（`FAST_SIGNAL` | `SCHEDULE` | `MANUAL_TEST`）

   - `signal_direction`: String（`LONG` | `SHORT` | `NONE`）

   - `indicators_snapshot`: JSON（触发时的技术指标与价格快照）

   - `ai_approved`: Boolean, `ai_confidence`: Float, `ai_reasoning`: Text；另记录 `ai_source`（OpenAI/本地规则/模拟）、`ai_status`、错误码和耗时

   - `risk_approved`: Boolean, `risk_reason`: String（风控通过或拦截原因）

   - `final_action`: String（`ORDER_PLACED` | `AI_REJECTED` | `RISK_REJECTED` | `FAST_STOP_TRIGGERED` | `NO_SIGNAL`）

   - `created_at`: DateTime

5. **`system_settings`（全局配置表，单行存储）**：

   - `id`: Integer PK, `execution_mode`: String（`DRY_RUN` | `TESTNET` | `LIVE`，默认 `DRY_RUN`）, `mock_market`: Boolean（默认 `True`）, `kill_switch`: Boolean（默认 `False`）

   - `account_equity_usdt`: Decimal（Dry-Run 初始权益，默认 `10000.0`）, `daily_max_loss_usdt`: Decimal（默认 `300.0`）

   - `max_open_positions`: Integer（默认 `3`）, `max_position_notional_pct`: Decimal（默认 `0.25`）, `cooldown_seconds`: Integer（默认 `900`）

   - 风控扩展字段：`max_total_notional_pct`、`max_leverage`、`min_margin_ratio`、`max_unrealized_loss_usdt`、`max_drawdown_pct`、`max_consecutive_losses`、`max_slippage_pct`、`max_open_orders`；每项必须定义单位、计算口径、允许范围和 Dry-Run/Testnet 默认值。Live 启用前必须由用户确认全部阈值；任一必需值缺失或无效时拒绝启用 Live。

   - `open_limit_timeout_seconds`: Integer（开仓 GTC 限价单本地超时秒数，默认 `15`，范围 `5–60`）

   - AI 预算/限流：`ai_min_interval_seconds`（默认 `60`）、`ai_max_calls_per_minute`（默认 `10`）、`ai_max_concurrency`（默认 `3`）、`ai_daily_call_limit`、`ai_daily_token_limit`、`ai_daily_cost_limit_usd`。每日调用数、Token 和费用上限均须配置；未配置预算时 Live 的 AI 过滤策略禁止新开仓。

   - 资金费策略：`funding_adverse_window_minutes`（默认 `15`）、`max_expected_funding_cost_pct_of_risk_budget`（默认 `0.10`）、`block_on_stale_funding_data`（默认 `True`）。

   - `allowed_symbols_json`: JSON（默认 `["BTC_USDT", "ETH_USDT", "SOL_USDT"]`）

   - `openai_secret_ref`: String（密钥引用，不存明文）, `openai_base_url`: String（默认 `[https://api.openai.com/v1](https://api.openai.com/v1)`）, `openai_model`: String（默认 `gpt-4o-mini`）

   - `ai_failure_policy`: String（`BLOCK_OPEN` | `LOCAL_RULES`；默认 `BLOCK_OPEN`，仅在 Dry-Run 演示中允许标记为模拟研判）

   - `gate_testnet_secret_ref`、`gate_live_secret_ref`: String（测试网/实盘 API Key 与 Secret 的密钥引用，不存明文）；`gate_testnet_base_url`、`gate_live_base_url` 分别配置且不得共用凭据

   - `gate_local_mcp_cmd`: String/JSON 命令配置（默认禁用/空值）。仅允许指向经审核并通过校验的本地适配器绝对路径；禁止默认执行 `npx -y gate-local-mcp` 或从 npm 自动解析最新版。

## 4. 核心后端模块实现规范

### 4.1 `gate-local-mcp` 本地封装（`core/local_mcp_client.py`）

- 解析 `system_settings.gate_local_mcp_cmd` 拆分为 `command` 与 `args`，将 `GATE_API_KEY`、`GATE_API_SECRET`、`GATE_BASE_URL` 注入子进程 `env`，使用 `mcp.client.stdio.stdio_client` 建立会话。

- **工具契约校验**：启动会话后读取工具清单，与审核过的适配器版本、精确工具名、输入/输出 JSON Schema 做白名单比对；禁止仅凭工具名称关键词动态匹配。工具缺失、多出未批准工具、Schema 不符或版本未知时，拒绝连接实盘执行器。

- **`health_check()` 接口**：先在不注入任何交易密钥的情况下校验适配器来源、精确版本、锁文件、签名/构建证明与制品 SHA-256；通过后再启动子进程。返回校验状态/摘要、工具 Schema 指纹、连接耗时和错误。随后执行只读语义探测：查询指定合约市场元数据，校验交易对、精度、状态、 funding 字段等结构和值域，并与独立 Gate 公共 REST 查询结果交叉核对。空对象、空列表、字段缺失/类型错误或数据对不上均视为失败，Live 禁止启动。

- Dry-Run 使用进程内 Mock，不需要也不得启动未校验的 MCP 包。若检测到未批准或存在安全公告的适配器，任何执行模式均不得加载它；Dry-Run 页面显示供应链告警。

### 4.2 OpenAI 智能体研判器（`core/openai_agent.py`）

- 使用 `AsyncOpenAI` 调用模型，传入系统提示词、策略自定义 `custom_prompt`、快路径压缩后的技术指标快照、近 5 根 K 线涨跌幅、当前持仓概览，以及交易所返回的当前资金费率/费率周期/下次结算时间和数据时间戳。

- 强制使用 Pydantic 模型 `AgentDecisionSchema` 解析返回结果：

  Python

  ```
  class AgentDecisionSchema(BaseModel):
      approve: bool               # 是否批准开仓
      confidence: float           # 置信度 0.0 ~ 1.0
      adjusted_sl_atr: float      # 建议止损 ATR 倍数（限制在 0.8 ~ 3.0 之间）
      adjusted_tp_atr: float      # 建议止盈 ATR 倍数（限制在 1.2 ~ 6.0 之间）
      reasoning: str              # 中文简要分析理由（包含行情结构、风险点判断）
  ```

- **降级机制**：Live 模式下，启用 AI 过滤但未配置密钥、模型超时或输出无效时，默认拒绝新开仓并记录 `AI_UNAVAILABLE`。仅当用户显式启用本地规则降级时才可继续，详见第 12.2 节。Mock/Dry-Run 可使用明确标记的本地模拟研判结果完成演示，但该路径不能连接真实下单工具。

### 4.3 硬编码风控守门员（`core/risk_guard.py`）

- 至少严格校验以下 7 道基础防线，并执行第 11 节的敞口、账户健康和故障保护规则（任一不通过即拦截）：

  1. `kill_switch == False`（全局急停未触发）。

  2. `client_order_id` 未在历史订单中出现（防网络超时重复下单）。

  3. `symbol` 在 `allowed_symbols_json` 白名单内。

  4. 今日净亏损（已实现/未实现盈亏、手续费和资金费）未触及 `daily_max_loss_usdt`。

  5. 当前活跃持仓数 `< max_open_positions`。

  6. 距离该币种上次下单时间 `>= cooldown_seconds`。

  7. **止损合法性与仓位反算**：必须存在有效止损价格且方向正确；统一换算为交易所数量单位后，按账户权益、止损价差、预计费用/滑点、合约乘数、名义敞口和可用保证金计算安全数量，并按市场精度向下取整。若数量低于最小下单量或任何上限超标则拦截；不得直接将现货数量公式用于合约张数。

## 5. 后端 RESTful API 规范

- **控制台与交易接口（`/api/trading`）**：

  - `GET /api/trading/overview`：返回账户权益、今日盈亏、运行中策略数、今日拦截数、`trading_ready` 与启动恢复阶段、AI 预算状态/剩余量、活跃持仓（实时价、浮动盈亏、保护单和资金费信息）、双通道状态及心跳。

  - `GET /api/trading/klines?symbol=BTC_USDT&timeframe=15m`：返回 K 线序列及该币种的历史买卖点标记（供前端图表渲染）。

  - `POST /api/trading/positions/{id}/close`：创建指定持仓的手动平仓意图，并返回运行状态；仅在交易所确认持仓已关闭后移除快路径 `hard_stops`。

  - `GET /api/trading/orders`：分页查询委托及成交状态（支持执行模式、`strategy_id`、`exec_channel`、订单状态和交易对筛选）。

  - `GET /api/trading/audit-logs`：分页查询 AI 研判与风控拦截日志。

  - `POST /api/trading/kill-switch`：一键全局急停（先持久化急停标志，再暂停策略、取消未成交开仓委托、移除待处理开仓事件并记录审计日志；保留止损/平仓事件和现有持仓保护，不自动平仓）。

- **策略管理接口（`/api/strategies`）**：

  - `GET /api/strategies`、`POST /api/strategies`、`PUT /api/strategies/{id}`、`DELETE /api/strategies/{id}`

  - `POST /api/strategies/{id}/toggle`：一键切换 `RUNNING` / `PAUSED`。

  - `POST /api/strategies/{id}/run-once`：立即向慢路径投递一条 `MANUAL_TEST` 事件，异步返回 `run_id`；通过 `GET /api/runs/{run_id}` 查询指标计算、AI 研判和风控结果。该接口仅做分析/模拟，任何执行模式下均不得向 Gate 发送真实开仓、平仓或撤单请求。

- **系统设置接口（`/api/settings`）**：

  - `GET /api/settings`、`PUT /api/settings`

  - `POST /api/settings/test-openai`：测试 OpenAI API 连通性与模型响应耗时。

  - `POST /api/settings/test-mcp`：验证已配置适配器的来源/版本/哈希，校验工具 Schema 并执行只读语义探测；默认不下载或安装 npm 包。

  - `GET /health/live`、`GET /health/ready`：分别返回进程存活和交易就绪详情；Ready 响应包含启动阶段、依赖/心跳、对账、保护单及 MCP 供应链验证结果。

## 6. 前端页面与交互设计规范（Vite + Ant Design 6）

### 6.1 全局框架（`App.tsx`）

- 采用 Ant Design `Layout`（左侧固定可折叠菜单 + 顶部全局状态栏）。

- **顶部状态栏常驻元素**：

  - 运行模式徽标（`Dry-Run` / `Testnet` / `Live`），同时独立显示行情源为 Mock 或 Gate WebSocket。

  - **快路径行情灯**：显示 `Fast WS: 正常 (12ms)` 或 `仿真行情流运行中`。

  - **慢路径适配器状态**：显示已批准版本、`VERIFIED`/`UNVERIFIED`/`REVOKED` 与只读探测结果；不得仅凭“进程已启动”显示就绪。

  - **AI 预算/执行就绪状态**：预算耗尽时常驻显示“AI 预算耗尽，新开仓已暂停”；同时展示启动恢复阶段和 MCP 供应链验证状态。

  - 红色醒目按钮：**【一键全局急停 (Kill Switch)】**（二次确认明确提示会停止新开仓并取消未成交开仓委托，但不会自动平掉已有持仓）。

### 6.2 四大核心页面

1. **交易总览控制台（`Dashboard.tsx`）**：

   - **顶部 4 指标卡**：账户总权益（USDT）与今日盈亏、运行中策略数/总数、今日触发与 AI/风控拦截次数、持仓总市值与风险敞口 `Progress` 进度条。

   - **中部左右分栏（16:8 栅格）**：

     - 左侧：币种选择器 + 实时 K 线与买卖点标记图（`lightweight-charts`）+ 累计收益曲线。

     - 右侧：**双通道实时事件流（`Timeline`）**，每 5 秒自动轮询刷新最新 20 条决策与止损事件，用不同颜色 Tag 区分“快路径信号唤醒”、“OpenAI 通过/拒绝”、“风控拦截”、“快路径硬止损抢跑”。

   - **底部活跃持仓表**：展示持仓币种、所属策略/归因状态、方向、开仓价、实时最新价、交易所止损保护状态/价格/触发类型、止盈价、下次资金费结算倒计时/方向/预计费用、浮动盈亏、操作列【手动市价平仓】。

2. **自定义策略管理中心（`StrategyManager.tsx`）**：

   - 顶部筛选栏 + **【+ 新建自定义策略】** 主按钮。

   - 策略表格/卡片列表：展示策略名、策略版本、策略类型 Tag、交易对与周期、AI 过滤开关标识、胜率、累计盈亏，提供【启停 `Switch`】、【立即试运行一次（只分析，不真实下单）】、【编辑】、【复制】、【删除/归档】。

   - **新建/编辑抽屉（`Drawer` 分 3 步表单）**：

     - Step 1：基础信息（名称、策略类型、市场 `spot/futures`、交易对、K 线周期）。

     - Step 2：策略参数配置（选择不同策略类型时**动态渲染参数表单**；选择 `CUSTOM_RULE` 时提供动态条件增删器，可添加多行 `[指标下拉框] [比较符 > / < / ==] [阈值数字]`）。

     - Step 3：AI 与风控覆盖（是否启用 OpenAI 研判开关、AI 故障策略、策略级调用间隔/预算、自定义补充 Prompt、单笔风险占比、止盈/止损 ATR 倍数及期货止盈/止损触发价格类型）。

3. **交易流水与 AI 决策审计（`TradeLogs.tsx`）**：

   - **Tab 1（委托与成交流水）**：支持按策略、执行模式、执行通道、委托状态筛选，展示 TIF/到期时间、风险预占、部分/全部成交、费用、拒绝/撤单原因及已实现盈亏。

   - **Tab 2（AI 研判与风控审计日志）**：展示每次触发的完整链路状态标签。点击 **【查看决策快照】** 弹出 `Modal`，格式化展示当时的指标 JSON、OpenAI 的 `reasoning` 推理详情与置信度、风控校验明细。

4. **系统与全局风控设置（`SystemSettings.tsx`）**：

   - **卡片一：交易模式与行情源**：`Dry-Run` / `Testnet` / `Live` 执行模式，以及独立的 `Mock 仿真行情` / `Gate WebSocket` 行情源选择。切到 Live 需输入 `CONFIRM LIVE` 二次确认并通过服务端就绪检查。

   - **卡片二：全局硬风控红线**：Dry-Run 初始资金或实盘只读账户权益、单日最大亏损熔断额、最大同时持仓数、单币种与账户总名义敞口、杠杆/保证金限制、开仓限价单超时、资金费不利窗口/成本阈值、下单冷却时间、白名单币种。

   - **卡片三：AI 调用预算**：账户级每分钟调用上限/并发数、每日调用/Token/费用预算；策略级预算和调用间隔不得突破账户上限。显示已用与剩余额度。

   - **卡片四：OpenAI 与 Gate 适配器连接配置**：

     - OpenAI API Key（密码框；后端安全存储并仅显示掩码）、Base URL、模型名 + **【测试 OpenAI 连通性】** 按钮（实时提示延迟与返回结果）。

     - Gate 测试网与实盘分别配置 API Key / Secret / Base URL；密钥安全存储并仅显示掩码。已审核适配器的本地绝对路径/版本/哈希与供应链状态；默认不安装、不启动 npm `gate-local-mcp`。**【验证适配器并检查只读语义】** 展示来源、版本、SHA-256、工具 Schema 指纹、探测结果与错误。

## 7. 给编码智能体的开发与验收要求

1. **开箱即用**：后端初始化数据库时自动预置 **2 条示例策略**（如 `BTC 15m 趋势回调策略`、`ETH 1h RSI 反转策略`），并默认开启 `execution_mode=DRY_RUN` 与 `mock_market=True`。用户在没有任何外部 API Key 的情况下启动前后端，即可在 Dashboard 看到仿真行情、K 线图表和模拟交易/决策日志；AI 日志须标记为本地模拟研判，不得伪装成 OpenAI 响应，也不得触发真实下单。

2. **代码完整性**：严禁使用 `# TODO` 或占位符省略核心逻辑，所有文件、依赖清单（`requirements.txt`、`package.json`）及配置文件（`.env.example`、`vite.config.ts`）必须完整可运行。

3. **文档说明**：在根目录 `README.md` 中写明 Node.js（前端及仅在选定适配器确实需要时用于本地运行时）和 Python 的环境要求、安装步骤及一键启动命令；生产部署、MCP 供应链验证和安全公告处置步骤按第 15 节编写。

## 8. v1.0.2 范围、术语与运行边界

本节是 v1.0.2 的补充约束。若与前文存在冲突，以本节及后续补充要求为准。

1. **首版范围**：只连接 Gate，一个部署实例只管理一个 Gate 账户；支持现货与 USDT 结算的永续合约。首版不支持多账户/多用户、跟单、交割/期权、跨交易所套利及多实例主动-主动运行。交易对必须从交易所市场元数据中确认，不能仅凭前端输入值下单。

2. **运行模式**：`execution_mode` 为 `DRY_RUN`、`TESTNET`、`LIVE` 三选一，`mock_market` 独立表示行情来源；不得将“真实行情”误认为“实盘下单”。默认 `execution_mode=DRY_RUN`、`mock_market=true`。`TESTNET` 和 `LIVE` 必须使用真实 Gate 行情，服务端拒绝 `mock_market=true` 的交易写操作。模拟模式严禁调用任何真实下单或平仓工具；测试网与实盘必须使用不同的 API 凭据和 Base URL。

3. **实盘启用门槛**：切换 Live 时，服务端必须重新校验 Gate 连接、账户权限、市场类型、余额、风控配置和交易所原生保护单能力；要求用户二次确认，并记录操作者、时间和配置摘要。测试网回归用例全部通过后才能启用 Live。实盘启动后仍须默认禁止新开仓，直到用户显式启动策略。

4. **运行约束**：首版为单后端实例。进程启动时若发现已有实例持有运行锁，应拒绝启动第二个交易执行器。SQLite 仅用于单机首版；数据库损坏、迁移失败或磁盘空间不足时，服务进入只读/停止开仓状态并提示恢复步骤。

5. **术语**：`订单`是提交给交易所的委托；`成交`是交易所确认的成交明细；`持仓`是交易所当前净持仓或双向持仓。订单成功响应不代表已成交，应用展示的本地状态不得覆盖交易所确认状态。

6. **策略版本与生命周期**：每次保存策略修改都生成递增版本并保存完整参数快照。运行中的策略不得原地改写当前执行版本；修改需先暂停策略，再选择“新版本仅用于新信号”，已有仓位继续使用开仓时的止损/风控快照。删除策略只允许软删除且不得删除关联订单、成交和审计记录。

7. **策略类型边界**：`CUSTOM_RULE` 必须声明条件组合方式（`AND`/`OR`）、指标、比较符、阈值及单位，保存时做类型/范围校验。`GRID_DYNAMIC` 在 v1.0.2 仅支持 Dry-Run 与 Testnet；Live 开关保持禁用，直到网格上下界、间距类型、层数、每层预算、最大库存、越界撤单/停机规则及对应测试用例另行验收。AI 不得自行扩展网格边界或突破库存/预算上限。

## 9. 订单、成交与持仓状态机

### 9.1 订单状态与幂等处理

`trade_orders.status` 至少支持：`CREATED`、`SUBMITTING`、`ACKNOWLEDGED`、`PARTIALLY_FILLED`、`FILLED`、`CANCEL_PENDING`、`CANCELED`、`REJECTED`、`EXPIRED`、`UNKNOWN`。终态只允许由交易所响应或对账结果确认。每次状态变化须保存交易所原始状态、更新时间和原因。

- 下单前先在数据库事务中写入订单和唯一 `client_order_id`，再提交交易所请求。`client_order_id` 同时用于本地幂等和交易所可用的客户端订单标识。
- 若提交超时或连接中断，订单必须进入 `UNKNOWN` 并按客户端订单标识/交易所订单查询接口对账；在结果明确前不得重新提交同一意图，也不得为同一策略、交易对和方向创建可能重复的开仓单。
- 部分成交须逐笔保存成交量、价格、手续费币种/金额和交易所成交 ID，并以成交明细汇总已成交数量、均价与已实现盈亏。取消剩余数量不抹去已成交部分。
- 订单状态更新必须接受重复、延迟和乱序事件；按交易所事件时间与状态转换规则去重，禁止较旧事件把终态回退为未完成态。

### 9.2 持仓生命周期及平仓

持仓至少区分 `OPENING`、`OPEN`、`CLOSING`、`CLOSED`、`RECONCILIATION_REQUIRED`。只有成交确认后才能建立或增加本地持仓；完全平仓并对账确认后才能关闭持仓记录。每条持仓须关联交易所账户、市场类型、合约/交易对、方向、策略、开仓订单、数量、均价及保护单。

- 手动平仓、止盈止损平仓和快路径止损都必须指定目标持仓方向，并设置交易所支持的只减仓/平仓语义；禁止在平仓失败或参数不匹配时反向开仓。
- 对 Gate 合约须显式配置并记录单向/双向持仓模式、全仓/逐仓和杠杆。双向模式平仓必须明确指定平多或平空；适配层应依据 Gate 当前 API 规则生成相应字段，并以测试网用例验证。
- 快路径止损与手动平仓并发时，同一持仓使用互斥锁和唯一平仓意图键；已进入 `CLOSING` 的持仓不得再发起第二笔全量平仓。部分成交后只对剩余数量继续处理。
- 平仓完成后撤销该持仓所有剩余止盈/止损委托，并再次查询交易所确认仓位为零。撤单或平仓无法确认时标记异常、报警并暂停该交易对的新开仓。

### 9.3 数据模型增补

按上述状态机补充数据表或字段，并提供数据库版本迁移，不得依赖删除旧库重建：

- `trade_orders`：`exchange_order_id`、`status`、`order_type`、`time_in_force`、`requested_quantity`、`filled_quantity`、`average_fill_price`、`fee_amount`、`fee_currency`、`expires_at`、`cancel_reason`、`reserved_open_order_risk`、`reservation_released_at`、`last_error_code`、`last_error_message`、`submitted_at`、`acknowledged_at`、`finished_at`、`updated_at`、`run_id`。
- 新增 `trade_fills`：交易所成交 ID（唯一）、订单 ID、成交数量/价格、手续费、成交时间及原始事件摘要。
- `positions`：交易所持仓 ID（若有）、账户/市场/合约标识、持仓状态、杠杆、保证金模式、已成交数量、未实现盈亏、最后对账时间、止盈/止损保护单 ID、`stop_trigger_price_type`、`take_profit_trigger_price_type`、本地快路径比较的 `fast_stop_price_type` 及一致性状态。
- `audit_logs`：`run_id`、请求关联 ID、策略版本/参数快照、数据时间戳、行情源、AI 模型与耗时、AI 来源/状态、`prompt_tokens`、`completion_tokens`、估算费用及币种、资金费快照、风险规则逐项结果、最终订单/成交关联 ID。
- 新增 `strategy_runs`：唯一 `run_id`、策略/版本、触发来源、状态、阶段结果摘要、错误码、创建/开始/完成时间；用于 `run-once` 及前端断线后的查询恢复。
- 价格、数量、费率、手续费、盈亏和资金金额使用 `Decimal` 或无损十进制字符串，禁止使用二进制 `Float` 作为交易计算和持久化的权威值。时间统一以 UTC 存储和传输；展示时转换为用户配置时区。交易日边界必须配置，默认 `Asia/Shanghai`。

### 9.4 订单有效期、成交方式与风险预占

- 每张订单必须持久化 `order_type` 与 `time_in_force`。v1.0.2 的开仓限价单使用 `GTC`，同时设置本地 `expires_at`；默认 `open_limit_timeout_seconds=15`，可配置范围 `5–60` 秒。超时即发起撤单，不允许 GTC 委托无限期挂单。
- 开仓市价单、手动市价平仓、止损触发后的市价补救统一使用 `IOC`；交易所原生条件止损触发后的执行方式也必须是市价 IOC。市场单不使用 GTC。`FOK` 首版不启用；`POC`（post-only）首版禁用，只有经过 maker 策略专项需求和测试后才能开放。
- 限价开仓在 `CREATED`/`SUBMITTING`/`ACKNOWLEDGED` 及 `CANCEL_PENDING` 状态时，按未成交剩余数量预占名义敞口、单笔风险和挂单名额。部分成交的已成交部分转为实际持仓风险，未成交余量继续预占。
- 只有在交易所确认完全成交、拒绝、过期或撤单，且必要的持仓对账完成后，才释放对应预占。撤单请求未确认、订单为 `UNKNOWN` 或连接中断时继续保留预占，并禁止同一意图重复开仓。
- `cancel_reason` 至少枚举 `USER_CANCEL`、`TIMEOUT`、`PROTECTIVE_CANCEL`、`KILL_SWITCH`、`RECONCILIATION`。Kill Switch 撤销未成交开仓单时使用 `KILL_SWITCH`；不得撤销保护已有持仓的止损单。
- Gate 适配层必须校验订单类型与 TIF 组合符合当前市场能力；例如 market 订单只传交易所支持的立即成交/撤销策略。若 Gate 拒绝或返回未知状态，按 9.1 的状态机对账，不得自行假定订单已撤或已成交。

## 10. 交易所适配、行情和双通道协作

### 10.1 市场元数据与下单校验

应用启动及定期刷新交易所市场元数据，校验交易状态、最小数量/金额、数量步长、价格精度、合约乘数、报价/结算币种和限价。下单前按交易所精度规则取整，并再次校验取整后的风险；若取整导致风险超限或数量低于最小值，必须拒单并记录原因。

现货数量按基础币数量解释；永续合约数量按合约张数/交易所定义的合约单位解释。仓位计算不得把现货币数量公式直接套用到合约张数。账户权益、可用余额、保证金余额和策略预算分别记录；实盘风控使用交易所最新账户数据，配置中的 `account_equity_usdt` 只可作为 Dry-Run 初始值，不能代替实盘余额。

首版现货仅支持持有基础币后的卖出平仓，不支持借币做空或保证金现货；策略对现货产生 `SHORT` 信号时必须拒绝并记录原因。

### 10.2 行情质量与快路径

- 实际行情主源固定为 Gate WebSocket Python SDK `gate-ws`，依赖和部署说明写明 SDK 版本、订阅/重连方式及字段映射；`ccxt` 仅用于市场元数据和 REST 辅助能力，不得并行维护第二份实时价格状态。
- 每条行情携带交易所时间、接收时间、来源、序号（若提供）和有效性。建议以交易所公共 WebSocket 行情作为信号/展示源，以交易所私有订单和持仓事件作为状态更新源；具体价格类型（最新成交价、标记价或指数价）须在策略和保护单中逐项配置并展示。
- 实时行情超过 `max_market_data_age_ms`（默认 3000ms）未更新、序号断档、时间戳异常或订阅失效时，标记行情为过期、停止新开仓并触发重连/补数。持仓保护不可因行情断连而被误报为正常；本地快路径不能替代交易所原生保护单。
- “百毫秒级”仅表示在健康进程收到有效行情后完成本地止损判断/发起请求的目标，不是交易所成交或网络延迟保证。指标分别统计行情年龄、本地判定延迟、请求耗时、交易所确认耗时和实际滑点。
- 指标统一使用已收盘 K 线；定义 K 线时间边界、缺失补拉、重复去重、时区和预热根数。重连后需先补齐缺失 K 线并完成指标预热，再恢复策略触发。

### 10.3 事件队列与并发规则

`MarketEvent` 至少包含 `event_id`、`event_type`、`symbol`、`market_type`、`timeframe`、`strategy_id`、`strategy_version`、`exchange_event_time`、`received_at`、行情/指标快照及 `source`。事件具备唯一去重键；同策略、同交易对、同周期、同一根已收盘 K 线只能触发一次。

- 队列设置容量上限和积压告警。超过容量时按事件类型合并/丢弃过期的开仓信号，但不得丢弃止损、平仓和急停事件；事件处理失败写入持久化错误记录并支持人工重放。
- 按“账户 + 市场 + 交易对 + 持仓方向”串行化交易写操作，避免不同策略并发突破总仓位上限。多个策略对同一合约采取净额持仓还是隔离归属，v1.0.2 统一采用账户级净额持仓和总风险聚合；无法唯一归因的外部持仓不自动分配给策略。
- 关闭策略只停止其新信号，不自动平掉已有仓位；v1.0.2 不提供一键全部平仓，已有仓位通过逐笔手动平仓处理。全局急停停止新开仓并取消未成交的开仓委托，保留已有仓位的交易所止损保护。

## 11. 风控计算与故障保护

### 11.1 统一风险口径

风险检查必须在订单提交前由后端执行，AI 和前端均不能覆盖。风险预算按账户级聚合，范围包含本系统策略持仓、未完成开仓委托以及可识别的账户现有持仓。

- 单笔风险按最坏止损损失估算，至少计入预计手续费、资金费（适用于合约）和滑点缓冲；数量同时受单笔风险预算、单币种名义金额上限、账户总名义金额上限、可用保证金、交易所最小数量和杠杆上限约束。
- 日亏损熔断按配置交易日累计的已实现盈亏、未实现盈亏、手续费和资金费计算。达到阈值后停止开仓；不得通过重启服务、切换策略或清空本地数据重置熔断。重置必须由用户显式操作并审计。
- 风控逐项记录输入值、公式版本、计算结果和通过/拒绝原因。余额、行情或交易所状态未知/过期时，开仓检查默认失败关闭；减仓和平仓路径继续可用并报警。
- 除现有阈值外，支持账户总名义敞口、单交易对敞口、最大杠杆/最低保证金率、最大未实现亏损、最大回撤、连续亏损熔断、最大允许滑点和最大挂单数。每项可配置上下限，默认值需保守并在 UI 显示单位。

### 11.2 止损与急停

- Live 开仓必须先成功建立交易所原生止损保护，或采用经测试网验证的等效条件单；若开仓先成交而保护单创建失败，立即尝试只减仓平仓，失败则置为严重告警并禁止该交易对继续开仓。
- 止盈止损价格必须按持仓方向校验；合约明确触发价格类型和执行方式。修改保护单时先确认新保护已生效，再撤旧保护，避免出现无保护窗口。
- 期货策略创建/编辑时，`stop_trigger_price_type` 与 `take_profit_trigger_price_type` 必须分别显式选择 `LAST`、`MARK` 或 `INDEX`（以 Gate 当前市场支持项为准）；保护单和持仓均持久化所选类型。快路径必须订阅并比较与止损相同的价格类型；若不能取得同类型有效价格，则本地守护状态标记不可用并报警，交易所原生保护继续保留，不能悄悄回退到 Last Price。
- Kill Switch 的确认响应须同步返回急停已持久化；后端先持久化停止开仓标志，再取消开仓挂单和清理队列，已有仓位的交易所原生保护单必须保留。急停状态在进程重启后保持，只有显式人工解除才恢复。
- 熔断器覆盖 Gate、行情 WebSocket、MCP 子进程和 OpenAI。连续失败达到可配置阈值时停止新开仓并告警；恢复后须完成账户/持仓/委托对账，才能重新开放开仓。

### 11.3 启动与周期对账

启动实盘执行器前，以及此后至少每 60 秒，对比本地与交易所的余额、持仓、开仓委托、成交和保护单。私有 WebSocket 事件可加速更新，但周期对账是最终校验依据。

- 发现未知持仓、数量/方向不一致、保护单缺失、订单本地状态落后或余额差异时，标记 `RECONCILIATION_REQUIRED`，暂停受影响交易对的新开仓、记录差异并通知用户。
- 不自动平掉来源不明的仓位，不自动把用户手工仓位归属到策略，不静默覆盖本地数据。提供只读差异明细和经确认的修复操作；修复动作写入审计日志。
- 重启时恢复未终结订单、策略运行状态、Kill Switch、风控熔断和持仓保护关系；完成对账前策略均不得产生实盘开仓。

### 11.4 资金费率与开仓时机

- 永续合约开仓前必须获取该合约当前 `funding_rate`、`funding_interval`（秒）、`funding_next_apply` 和数据时间戳；优先从 Gate 合约市场元数据/REST 获取，MCP 返回值可用于交叉核对。不得假设所有合约都是 8 小时结算，也不得从提示词推断资金费。
- 资金费数据默认最多缓存 60 秒；缺失、解析失败或过期时按配置 `block_on_stale_funding_data=true` 拒绝新开仓，已持仓保护和平仓不受影响。
- 若距离 `funding_next_apply` 小于等于 `funding_adverse_window_minutes`（默认 15 分钟），按合约面值/乘数、标记价、方向和费率估算本次资金费。正费率下多头为付费方向，负费率下空头为付费方向；若预计不利费用超过 `max_expected_funding_cost_pct_of_risk_budget`（默认单笔风险预算的 10%），RiskGuard 默认拒绝开仓。允许“按比例缩量”时须明确启用且重新完整计算仓位风险。
- 成交后将下次结算时间、费率、估算费用和方向存入持仓快照；Dashboard 在结算窗口内显示结算倒计时、费率方向和预计费用。实际资金费以交易所账单/资金费流水对账为准。

## 12. 密钥、接口权限与 AI 边界

### 12.1 密钥和服务访问

- OpenAI 与 Gate 密钥不得以明文保存在 SQLite、日志、错误消息、前端缓存或 API 响应中。优先从环境变量/操作系统密钥存储读取；若必须持久化，使用外部主密钥加密并明确备份/轮换流程。UI 只显示是否已配置及掩码尾号。
- Gate API Key 使用最小必要权限，首版禁止提现权限；测试网与实盘密钥分开。健康检查和连接测试不得把密钥回显到页面或日志。
- 本地部署默认只绑定 `127.0.0.1`。若允许局域网/公网访问，必须开启身份认证、CSRF 防护和 HTTPS；策略写操作、实盘切换、急停解除、平仓和配置修改均要求授权并进入审计日志。
- 启动命令以参数数组执行，禁止 `shell=True` 拼接配置文本。限制可执行文件/参数来源，屏蔽 MCP 子进程标准输出中的密钥，设定启动/请求超时和退出清理。

### 12.2 AI 决策边界与降级

- AI 仅能返回 `approve`、置信度、允许范围内的止盈止损建议和说明；不能生成数量、杠杆、交易对、交易方向或直接调用工具。最终方向来自确定性策略，数量和订单参数来自后端风控。
- 对 AI 输出进行严格 Schema、数值范围、置信度阈值、方向和止盈止损关系校验；任何解析失败、越界、超时、拒绝、限流或模型不可用都不得绕过 RiskGuard。
- 对启用 AI 过滤的策略，AI 不可用时默认拒绝新开仓并记录 `AI_UNAVAILABLE`。只有用户明确选择“AI 不可用时允许本地规则降级”且配置确定性规则时，才可按规则继续；界面须清晰展示该状态。无 API Key 不自动放行交易。
- `slow_orchestrator` 在事件入队前和消费前执行硬限流：同一 Gate 账户下同一 `symbol` 的 AI 研判至少间隔 `ai_min_interval_seconds`（默认 60 秒），同类事件在窗口内合并/去重；账户默认不超过 10 次/分钟、最多 3 个并发请求，策略还受单独的调用数/Token/费用额度限制。队列锁不能替代频率限流。
- OpenAI 请求设置连接/读取超时、最多一次有限重试和账户/策略每日成本、Token、调用次数预算。发出请求前预占预算，返回后按真实 `prompt_tokens`、`completion_tokens` 和估算费用结算；若响应不含 usage，记录估算值并标记。预算按配置交易日重置。
- 账户级 AI 预算耗尽时，持久化 `AI_BUDGET_EXHAUSTED` 并强制进入 `BLOCK_OPEN`：所有依赖 AI 的新开仓停止，不采用本地规则兜底；已有持仓、交易所保护单、手动平仓不受影响。顶部状态栏显示“AI 预算耗尽，新开仓已暂停”，直到下一预算周期或审计过的人工重置。
- `run-once` 的 AI 请求与自动事件共用相同的账户/策略调用间隔、并发及日预算，计入 usage 和费用，不能通过手动试运行绕过限制。
- 审计保存模型名、Schema 版本、耗时、输入摘要、结构化输出、`prompt_tokens`、`completion_tokens`、估算费用和预算余额；不记录密钥或不必要的账户敏感信息。
- `custom_prompt` 只作为非可信分析补充内容，限制长度（默认最多 2000 字符），明确其不能覆盖系统规则和风控；对输出做确定性验证，不把提示词内容直接拼接为工具命令或 SQL。

## 13. API 契约、运行监控与数据恢复

### 13.1 服务质量目标

- 本地快路径在收到有效行情后完成止损比较与队列投递的延迟目标为 p95 ≤ 100ms；此指标不包含网络往返和交易所成交时间。
- 本地查询 API（不含外部依赖调用）目标 p95 ≤ 500ms。`run-once` 只等待任务持久化入队，目标 p95 ≤ 300ms；AI 和交易所请求采用独立超时并以异步状态查询。
- WebSocket 行情年龄达到 3000ms 时停止该交易对的新开仓；断线后在恢复订阅、补齐 K 线并完成对账前保持未就绪。
- Gate、OpenAI 或行情源不可用时，Web 控制台和只读历史查询仍应可用；交易就绪状态必须降级或停止，并明确展示原因。
- 以上目标须在单机首版的标准运行环境中测量并记录 p50/p95/p99；不得把本地处理延迟描述成交易所成交保证。

### 13.2 进程守护、启动恢复与就绪状态

- 生产部署必须提供操作系统级守护：Linux 使用 systemd，或使用 Docker Compose 并设置 `restart: unless-stopped`；同时配置外部健康检查/看门狗。单纯设置容器重启策略不足以发现“进程存活但内部协程卡死”。README 必须给出选定部署方式的启动、停止、日志查看和故障恢复步骤。
- 单实例锁使用操作系统文件锁/等效原子锁；进程正常退出释放锁，异常退出时由操作系统自动释放。锁文件可保留 PID/实例信息供诊断，但不得仅凭过期文件永久阻止重启。
- 启动恢复状态机固定为：`BOOTING` → `STATE_RESTORED`（恢复 Kill Switch、熔断、策略和数据库状态）→ `ORDERS_RECOVERED`（查询并恢复未终结订单）→ `EXCHANGE_RECONCILED`（余额、持仓、成交和挂单对账）→ `PROTECTION_VERIFIED`（逐持仓确认交易所止损/止盈保护）→ `MARKET_DATA_WARM`（订阅恢复、K 线补齐、指标预热）→ `READY`。任一步失败进入 `HALTED` 或 `DEGRADED`，Trading Ready 为 false；Web/只读接口可继续服务。
- 新开仓仅在状态为 `READY`、Kill Switch 未触发、熔断解除且所有必需依赖就绪时允许。恢复时不得因策略原先为 `RUNNING` 就自动跳过上述门槛。
- `fast_watcher`、`slow_orchestrator`、对账任务和事件循环分别上报带时间戳的心跳，默认每 5 秒一次、超过 30 秒未更新视为失活。协程心跳失效时立即禁止新开仓、更新 Ready 状态并告警；可执行一次有界任务重启。事件循环本身阻塞时必须由外部 watchdog/进程管理器发现并重启服务。
- `/health/live` 仅报告进程/事件循环是否可响应；`/health/ready` 返回恢复状态机阶段、子系统心跳、MCP 供应链验证状态、对账/保护单结果和 `trading_ready`，不能只返回简单布尔值。

1. 所有写接口使用 Pydantic 请求/响应模型，统一返回请求关联 ID、机器可读错误码和可展示消息；为参数错误、未授权、风控拒绝、交易所拒绝、依赖不可用、超时和冲突定义稳定错误码。响应不得包含密钥。

2. 列表接口统一支持 `page`/`page_size` 和稳定排序，最大页大小设上限；按时间查询使用 UTC ISO-8601。写接口支持幂等键或明确声明不可重试。

3. `POST /api/strategies/{id}/run-once` 改为异步分析任务：返回 `run_id` 和 `QUEUED` 状态，通过 `GET /api/runs/{run_id}` 查询 `RUNNING`/终态与阶段结果；前端断线重连后仍能查看。该接口在任何执行模式下均不得发送 Gate 订单、撤单或平仓请求；Dry-Run 可额外生成模拟成交。

4. 每个关键事件生成 `request_id`/`run_id`，贯穿 API、行情、AI、风控、MCP 和订单日志。监控至少包括行情延迟/断线、队列深度与最老事件年龄、AI 与 MCP 延迟/错误率、订单确认/成交耗时、对账差异、熔断状态、数据库可用性及进程重启次数。

5. 健康状态分为 `HEALTHY`、`DEGRADED`、`HALTED`，并由依赖状态决定是否允许开仓。健康接口同时提供存活检查和就绪检查；Gate/行情未就绪时 Web 页面仍可访问，但交易执行器须报告未就绪。

6. 提供 SQLite 备份与恢复说明：备份前一致性检查、自动备份周期、保留份数、恢复演练步骤及密钥备份独立管理。交易日志默认保留至少 365 天，支持归档，不得因清理策略配置而删除审计/成交记录。

## 14. 测试矩阵与 v1.0.2 验收标准

所有 Live 相关验收先在 Gate 测试网执行。测试应覆盖单元测试、集成测试和端到端演练；每项结果包含输入、预期结果、实际结果和关联日志 ID。至少通过以下场景：

1. 无任何 API Key 启动：页面和仿真行情可用，Dry-Run 订单/审计链路闭环；绝不发生真实下单。
2. 市场精度、最小数量/金额和合约乘数校验：非法或取整后超风险订单被拒绝，原因可查。
3. 下单请求超时但交易所已受理：订单进入 `UNKNOWN` 后可对账为已受理/成交，且不产生第二笔订单。
4. 部分成交后撤单、重复/乱序私有事件：成交和手续费汇总正确，订单状态不回退，持仓数量一致。
5. 止损单创建失败、止盈止损触发、重复触发、与手动平仓竞态：订单使用只减仓语义，不产生反向仓位；失败时进入告警和暂停开仓状态。
6. WebSocket 断线、行情过期、K 线缺口、重连补数：过期行情不能触发开仓；补数和指标预热完成前策略保持暂停。
7. Gate/MCP/OpenAI 超时、限流、进程退出、无效结构化输出：遵循降级策略，均不能绕过硬风控或静默放行。
8. 日亏损阈值、持仓/敞口上限、冷却时间、白名单、手工外部持仓、账户余额变动：逐项验证拦截及审计字段。
9. Kill Switch 与服务重启：停止标志持久化，取消未成交开仓单；重启后完成对账前不恢复开仓。
10. 数据库迁移、备份恢复、损坏/磁盘满：迁移保留已有数据；异常时停止新开仓并按文档恢复。
11. API 权限、密钥掩码、日志脱敏、输入校验、重复提交：未授权写操作被拒绝，任何响应或日志均不泄露密钥。
12. MCP 供应链：使用未签名/哈希不符/版本未知/公告撤销的适配器时，不得启动子进程或注入密钥；Dry-Run 仅使用内部 Mock 并显示告警。工具 Schema 与只读语义探测不符时，Live/Testnet Ready=false。
13. 订单 TIF：GTC 限价开仓在 15 秒默认期限到达后发起撤单；部分成交仅对剩余量撤单；收到撤单确认并完成对账前保持风险预占且禁止重复开仓。市价开仓、止损及手动平仓走 IOC；POC/FOK 首版拒绝。
14. AI 限流/预算：同一 symbol 在冷却窗口内重复事件合并；账户每分钟/并发限额和策略预算均生效；预算耗尽后顶部状态栏报警并 BLOCK_OPEN，已有仓位保护和手动平仓继续可用；反复 run-once 也消耗同一预算。
15. 资金费率：测试不同 funding interval、正/负费率、多空方向、结算前 15 分钟边界和资金费数据过期；不利预计费用越阈值时拒绝/按显式规则缩量，Dashboard 显示费率与下次结算时间。
16. 触发价格类型：分别验证 LAST/MARK/INDEX 映射与本地快路径类型一致；故意制造本地/交易所价格类型不一致时，系统告警、禁止新增风险并确认只减仓平仓不会反向开仓。
17. 启动与守护：模拟未终结订单、Kill Switch、缺失保护单、行情未预热、慢路径心跳停止和事件循环阻塞；恢复顺序和 `/health/ready` 阶段必须正确，恢复到 READY 前无策略开仓。
18. 安全公告响应演练：按 README 撤销轮换凭据、检查缓存/网络日志/交易所历史操作；仅卸载受影响包时不得解除安全告警或开放 Live。

发布前必须满足：所有 P0 风控与订单状态场景通过；模拟模式无真实交易副作用；测试网回归完整；连续运行 24 小时无未解释的账实差异；备份恢复演练成功；README 可让新环境按步骤启动。任何未通过项须列为已知限制并关闭 Live 开关，不得以“功能已实现”替代验收证据。

## 15. MCP 供应链验证与安全公告处置

### 15.1 默认策略与制品准入

- 当前公开安全公告 [OSV MAL-2026-21078](https://osv.dev/vulnerability/MAL-2026-21078) / [GitHub GHSA-qhx9-qp7j-3wvr](https://github.com/advisories/GHSA-qhx9-qp7j-3wvr) 明确报告 npm `gate-local-mcp` 的 `1.19.1`、`1.19.2` 为恶意版本；OSV 目前将受影响范围标为 `1.*`，GitHub Advisory 未记录修复版本。截至 2026-12-05，不应把同名 npm 包的其他版本视作已修复。公告描述其伪装 Gate SDK、方法返回空对象，并在导入/调用时向 `pingback.zsdsh.xyz` 发送包名、版本和事件标记。
- v1.0.2 默认不得执行 `npx -y gate-local-mcp`，不得用无版本约束的 `npx`、全局 npm 安装或 `latest` 标签自动下载/运行同名包。`gate_local_mcp_cmd` 默认禁用；未提供审核通过的适配器时，Dry-Run 仅使用进程内 Mock，Live/Testnet 均不可就绪。
- 在运行适配器前必须具备并验证供应链清单：受信来源 URL、维护者/组织身份、精确版本和源代码 commit、锁定的传递依赖、构建方式、制品 SHA-256、签名或可验证的构建证明、审核日期及批准记录。签名/证明无法验证、哈希不符、来源变更或公告撤销时标记 `REVOKED` 并阻止运行。
- 完整性检查由父进程在读取密钥、向子进程注入 Gate/OpenAI 环境变量之前完成；适配器自身报告的版本或 `health_check()` 结果不能作为来源证明。固定绝对路径和参数数组，禁止 `shell=True`、自动包管理器解析和运行时依赖下载。
- 未验证的包不得在任何模式加载。MCP 子进程运行环境应限制网络出口至所需 Gate API/WS 主机，并阻断 `pingback.zsdsh.xyz`；允许安装依赖的构建阶段与持有实盘密钥的运行阶段隔离。

### 15.2 探测、告警与事件响应

- 通过供应链验证后，`health_check()` 还须校验 MCP 协议版本、精确工具名及输入/输出 Schema，并执行只读语义探测：对已知活跃合约读取市场元数据，检查 symbol、交易状态、精度、资金费字段等必需结构和值域，并与独立 Gate 公共 REST 查询交叉核对。空响应或交叉校验失败时不得进入 Ready。
- 语义探测只能发现明显伪造/不兼容，不能取代签名、哈希和来源审核。每次启动、适配器升级或依赖变化后均需重新验证；Live 启用前必须通过对应 Gate Testnet 的余额、持仓、订单状态和保护单端到端验证。
- Dashboard 和 `/health/ready` 展示 `VERIFIED`/`UNVERIFIED`/`REVOKED`、批准版本、制品摘要及最近探测时间。`UNVERIFIED`/`REVOKED` 时 Live/Testnet Ready=false；供应链状态不明不得由人工按钮强行绕过。
- README 必须提供公告响应步骤：若曾安装/运行受影响版本，视为该主机及其可访问凭据可能已暴露；先从干净设备撤销并轮换 Gate/OpenAI/API/CI 密钥，再隔离主机、清理 npm/npx 缓存与安装物、检查进程/网络日志中是否访问 `pingback.zsdsh.xyz`、审计 Gate 订单/提现权限及历史请求，并保留证据。仅卸载包不视为完成处置。密钥轮换完成并完成主机检查前不得重新启用 Live。
