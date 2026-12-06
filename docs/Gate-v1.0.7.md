# 产品与技术需求文档（PRD）：智能体量化交易系统（Gate 直连 · 单通道编排）

**版本：v1.0.7（在 v1.0.6 基础上接入消息面情报与事件窗硬风控 · NewsIntel）**  
**修订日期：2026-12-06**  
**文件名：`Gate-v1.0.7.md`（与内容版本一致）**  
**继承：`Gate-v1.0.6.md` 全部业务约束、资金安全红线与已落地能力；本稿以「NewsIntel 集成」为主。**  
**专项 PRD：`docs/NewsIntel-v1.1.md`（内容版本 v1.1.1；行为规格权威来源）**  
**代码版本：`main.py` / README / 前端页脚 = `1.0.7`**

---

## 版本变更摘要

### v1.0.6 → v1.0.7（本稿）

在交易编排不变的前提下，补齐「宏观/币圈消息面 → 事件窗 / 冷静期 → 硬风控」链路。相对初稿 M1，本版代码已收口下列能力：

1. **NewsIntel 运行时**：`NewsIntelRuntime` 随进程启停；内置 A 级日历模板 + CSV 导入；窗口状态持久化；启动重建；lease 心跳。
2. **RiskGuard 插入消息面约束**：Kill / Ready 之后、白名单之前；`NEWS_WINDOW_BLOCK` / `NEWS_LEVERAGE_CAP` / 恢复失败锁 / lease 过期保持。
3. **进窗处置**：冻结开仓 → 撤销 scope 内未成交**开仓单**（保护单不撤）→ 可选 `reduce` / `tighten` → 约束快照；默认 `position_action=none`。
4. **存量动作（已联调）**
   - `reduce`：`reduceOnly` + 意图日志 + 幂等 `ni-rd-{window}-{pos}`；Dry-Run 本地减仓。
   - `tighten`：5m/14 ATR 只收紧止损并重挂保护单；无 K 线则跳过。
5. **出窗 / 合并**
   - 默认仅时间到；`vol_release_enabled=true` 时 ATR 未回落可延长（`window_extend_min` × `window_max_extensions`）。
   - 日历窗间隔 &lt; `merge_gap_min` 合并（`merged_from`）；**COOLDOWN 不参与合并**。
6. **快讯 COOLDOWN**：关键词粗分；A=30m 禁开 / B=15m 杠杆上限；**不撤单、不减仓、不 slippage**；与 `IN_WINDOW` 并存时后者优先。
7. **Webhook HMAC**：`HMAC-SHA256(timestamp.nonce.body)` + ±5min + nonce 防重放 + body≤64KB + 限流；密钥轮换；控制台粘贴走 `/feed/manual`。
8. **确认数据**：Farside BTC ETF 净流（EOD，仅告警）+ FedWatch 探活；失败只降级 `data_trust`。
9. **API / Ready / Metrics**：`/api/news/*`、`/api/metrics/news-intel`；overview / ready 暴露 `news_intel`。
10. **前端「消息情报」**：日历、CSV、快讯、确认、源健康、设置（含密钥轮换 / 冷静期 / vol / merge）、人工解除；顶栏 `News:` Tag。
11. **样例日历**：`docs/news_calendar_sample.csv`、`docs/news_calendar_2026w50.csv`（2026-12 Dec 8–9 FOMC）。

### 自 v1.0.6 继承且仍有效（摘要）

- PrivateFeed 事件对账 + 60s REST 兜底；回测 API / `strategy_metrics`；auto_size checklist / probe。
- 意图日志先写后发、无保护窗口 ≤3s、有仓必有止损、Kill Switch 持久化。
- AI 超时 8s / 熔断；行情过期只停开仓；TrailOrder 禁止；无 MCP；`127.0.0.1`。

### 自 v1.0.3 / v1.0.5 继承的业务约束（仍有效）

1. 条件单仅普通条件单/计划委托；TrailOrder 禁止。  
2. Gate 写入限流：令牌桶/最小间隔、429 退避、保护性平仓优先。  
3. 不支持 `dual_plus`；`pos_margin_mode` 显式记录。  
4. `funding_interval` 不得跨结算点缓存。  
5. AI：`openai` | `deepseek`。  
6. 本机单用户、免登录、Windows 首选；前端仅 HTTP 轮询。

---

## 1. 项目概述与核心架构

### 1.1 目标

构建可落地的全栈自动化量化交易系统：Web 配置多策略，后台 7×24 盯盘、AI 定性研判、硬风控拦截、自动下单与止损补救；并在高冲击宏观/币圈事件前后默认偏防守。

**第一优先级不是收益，是「任何单点故障都不会造成不可控亏损」。**  
**消息面原则：只提供环境态与防守约束，从不直接生成开仓方向；AI 不得替代事件窗硬风控。**

### 1.2 核心架构：单通道统一编排 + NewsIntel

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
│                            │                 ▲ (含 News 约束)  (REST)    │
│                            └─────────────────┼──────────────────────┘    │
│                                              │                           │
│  NewsIntelRuntime                                                            │
│    ├─ CalendarSync / Templates / CSV                                         │
│    ├─ EventWindowManager (IN_WINDOW · merge · vol_release · reduce/tighten)│
│    ├─ Cooldown (快讯 A/B)                                                    │
│    ├─ WebhookGuard (HMAC)                                                    │
│    └─ Confirm adapters ──▶ SharedBus.news_intel ──▶ RiskGuard              │
│                                                                          │
│         ┌───────────────────────────────┬───────────────────┐            │
│         ▼                               ▼                   ▼            │
│   PrivateFeed                      Reconciler           Notifier         │
│   (私有WS事件)                   (BOOT/EVENT/PERIODIC)  (toast/webhook) │
│         └───────────────────────────────┴───────────────────┘            │
│                                         │                                │
│                    SQLite + SharedBus + TimeSync + Backtest              │
└──────────────────────────────────────────────────────────────────────────┘
                ▲ HTTP 轮询（默认 5s）
                │
         Web 控制台（+ 消息情报页）
```

**职责划分**

| 模块 | 职责 | LLM | v1.0.7 状态 |
| --- | --- | --- | --- |
| `MarketFeed` | 公共 WS；过期只停开仓 | 否 | 已落地 |
| `StrategyEngine` / `indicators` | 确定性信号；实盘/回测共用 | 否 | 已落地 |
| `StopMonitor` | 双通道只减仓 | 否 | 已落地 |
| `PrivateFeed` | 私有 WS → 事件对账 | 否 | 已落地（v1.0.6） |
| `TradingOrchestrator` | 信号闭环；意图；无保护窗口 | 协调 | 已落地 |
| `OpenAIAgent` | 结构化研判；超时/熔断 | 是 | 已落地 |
| `RiskGuard` | 固定顺序硬风控（含 News） | 否 | **v1.0.7 加深** |
| `GateClient` | REST / Mock / auto_size；`cancel_price_order` | 否 | 已落地 |
| `Reconciler` | BOOT/EVENT/PERIODIC | 否 | 已落地 |
| `Notifier` | toast / 日志 / webhook | 否 | 已落地（复用 News 告警） |
| `TimeSync` | 交易所时钟；`now()` 供事件窗 | 否 | **v1.0.7 加深** |
| `NewsIntelRuntime` | 日历/确认源/窗口/lease/恢复/tick | 否 | **v1.0.7 新增** |
| `EventWindowManager` | 进/出窗、合并、vol 延长、存量动作 | 否 | **v1.0.7 新增** |
| `Cooldown` / `WebhookGuard` | 突发冷静期 / HMAC 推入 | 否 | **v1.0.7 新增** |
| `backtest/*` / `auto_size_check` | 回测与条件单核对 | 否 | 已落地（v1.0.6） |

**运行要点（相对 v1.0.6 增量）**

1. 事件窗 / COOLDOWN 边界比较一律用 `TimeSync.now()`。  
2. 开仓风控顺序见 §4.3；News 约束纯内存读取（`<5ms`），读失败偏严。  
3. 宏观事件默认 `scope=ALL`；币种事件可为 `SYMBOL` / `SYMBOL_SET`。  
4. lease 由 Runtime 心跳续约；过期**保持最后禁开约束**并 P0，不静默放行。  
5. phase 优先级：`IN_WINDOW` &gt; `COOLDOWN` &gt; `IDLE`（另有恢复失败锁）。  
6. ETF 净流为 T+1 EOD，**禁止用于盘中硬风控**；仅展示/告警。  
7. 消息面**从不直接开仓**；`risk_bias` 若有仅展示。

---

## 2. 技术栈与目录

### 2.1 技术栈

同 v1.0.6；增量依赖：`python-multipart`（日历 CSV 上传）。

### 2.2 目录结构（`gate-boot/`，相对 v1.0.6 增量）

```
gate-boot/
├── backend/app/
│   ├── main.py                         # 启停 news_intel_runtime；ready 含 news_intel；version=1.0.7
│   ├── models.py                       # + ni_* 表
│   ├── core/
│   │   ├── time_sync.py                # + now() / skew_critical()
│   │   ├── shared_bus.py               # + news_intel 状态字典
│   │   ├── risk_guard.py               # + News 约束检查
│   │   ├── gate_client.py              # + cancel_price_order（进窗撤单）
│   │   └── news_intel/                 # ★ v1.0.7
│   │       ├── runtime.py              # tick / lease / trust / 恢复
│   │       ├── event_window.py         # 进/出窗 · merge · vol · reduce/tighten
│   │       ├── cooldown.py             # 快讯 A/B → COOLDOWN
│   │       ├── webhook_security.py     # HMAC + nonce + 限流
│   │       ├── window_merge.py         # 日历窗合并规划
│   │       ├── position_actions.py     # reduce / tighten / ATR
│   │       ├── risk_bridge.py          # SharedBus → RiskGuard 热路径
│   │       ├── order_classify.py       # 开仓单 vs 保护单
│   │       ├── calendar_sync.py        # CSV / upsert / seed
│   │       ├── templates.py            # 内置 A 级模板
│   │       ├── taxonomy.py             # 关键词粗分 + scope 解析
│   │       ├── settings_store.py       # ni_settings
│   │       ├── defaults.py
│   │       └── adapters/{etf_flow,fedwatch}.py
│   └── api/
│       ├── news_intel.py               # ★ /api/news/*
│       └── metrics.py                  # + /news-intel
├── frontend/src/
│   ├── pages/NewsIntel.tsx             # ★ 消息情报
│   ├── App.tsx                         # 导航 + News Tag
│   └── api/client.ts                   # news API
├── docs/
│   ├── NewsIntel-v1.1.md               # 专项行为规格（v1.1.1）
│   ├── news_calendar_sample.csv
│   ├── news_calendar_2026w50.csv       # 本周 FOMC 样例
│   └── news_calendar_2026w50.md
├── Gate-v1.0.7.md
└── …
```

---

## 3. 数据模型（要点）

### 3.1 宿主表（同 v1.0.6）

`strategies`、`positions`、`trade_orders`、`trade_fills`、`audit_logs`、`strategy_runs`、`system_settings`、`order_intents`、`position_stops`、`strategy_metrics`、`alerts`、`reconciliation_runs`。

### 3.2 NewsIntel 表（v1.0.7）

| 表 | 用途 |
| --- | --- |
| `ni_calendar_events` | 经济日历/模板/导入事件（含 FOMC `decision_at`/`press_at`、scope） |
| `ni_window_state` | 事件窗 / COOLDOWN 持久化（禁止只存内存）；`merged_from` / `extensions` |
| `ni_constraint_snapshots` | 进窗规则快照 + lease |
| `ni_news_items` | 快讯入库（severity / category / scope） |
| `ni_confirm_metrics` | ETF / FedWatch 等确认数据（含 `as_of`/`is_eod`） |
| `ni_source_health` | 源健康 |
| `ni_settings` | News 配置键值（含 `webhook_secret`；与 `system_settings` 分离） |
| `ni_raw_payload` | 原始响应审计（预留） |

审计（`audit_logs.trigger_source=NEWS_INTEL`）：进窗 / 出窗 / 人工解除 / 减仓 / 收紧 / COOLDOWN 进入 / 合并等。

---

## 4. 核心模块规范

### 4.1～4.2 / 4.4～4.9

同 v1.0.6（`GateClient`、`OpenAIAgent`、Orchestrator、Feed、PrivateFeed、Reconciler、Notifier、auto_size_check），除非下文显式覆盖。

### 4.3 `RiskGuard` 检查顺序（v1.0.7）

```
急停 → 对账/行情过期
→ NewsIntel 事件窗约束（禁开 / 杠杆上限 / 恢复失败锁 / lease 过期保持）
→ 幂等(intent) → 白名单 → 价格合法性
→ 资金费率 → 敞口/杠杆/日单量 → 冷却/日亏/连亏
→ AI 预算/熔断 → 止损距离 → 仓位反算 → 下单
```

**新增拒绝码**

| 码 | 含义 |
| --- | --- |
| `NEWS_WINDOW_BLOCK` | A 级 `IN_WINDOW` / A 级 `COOLDOWN` / slippage 相关禁开 |
| `NEWS_LEVERAGE_CAP` | B 级窗内或 B 级 COOLDOWN 杠杆超过 News 上限 |
| `NEWS_RECOVERY_FAIL_CLOSED` | 窗口恢复失败，强制禁开至人工解除 |
| `NEWS_LEASE_EXPIRED` | lease 过期，保持防守 |
| `NEWS_TRUST_FAIL_CLOSED` | `data_trust=UNAVAILABLE` 且 `fail_closed=true` |
| `NEWS_BRIDGE_ERROR` | 读约束异常，偏严禁开 |

### 4.8 `TimeSync`（加深）

- `now()`：按 `offset_ms` 返回交易所对齐的 UTC naive datetime。  
- 时钟严重偏移：记 `news_intel.clock_skew`；与宿主一致偏防守。

### 4.10 `NewsIntel`（v1.0.7）

详细行为以 `docs/NewsIntel-v1.1.md` 为准。宿主集成摘要：

| 能力 | 行为 |
| --- | --- |
| 日历 | 内置模板（`reference_only` + `source_url`）+ CSV 导入 |
| FOMC | 父事件双锚点：`[decision−30m, press+60m]` |
| 等级 | A：禁开+撤开仓单（可 reduce/tighten）；B：仅 `max_leverage`（默认 3）；C：展示 |
| Scope | `ALL` / `SYMBOL` / `SYMBOL_SET` |
| 进窗 | 冻结 → 分类撤单 → 可选存量动作 → 快照；默认 `position_action=none`，`reduce_ratio=0.5` |
| 出窗 | 默认仅时间到；可选 `vol_release` 按 ATR 延长 |
| 合并 | 日历窗 `merge_gap_min`；COOLDOWN 永不合并进日历窗 |
| COOLDOWN | 快讯 A=30m / B=15m；禁开或杠杆帽；**不撤单 / 不减仓 / 无 slippage** |
| 开仓单判定 | `reduceOnly` / `auto_size=close_*` / `position_stops` → 保护单不撤；未知不撤+告警 |
| Dry-Run | 本地 DB 开仓单标 CANCELLED；不打真实撤单；reduce/tighten 写本地意图 |
| Fail-Safe | STALE 不放宽已知窗；恢复失败 → IN_WINDOW+ALL；lease 过期保持约束 |
| 确认源 | ETF（告警）/ FedWatch 探活 |
| Webhook | HMAC + 时间戳 + nonce + 限流；密钥未配置允许本机无签名 |
| 关键词 | 被盗/hack/depeg/SEC 不利等 → A；「否认被盗」→ C 不进 COOLDOWN |

**状态机（宿主可见 phase）**

```
IDLE ──▶ ALERTING(预提醒) ──▶ IN_WINDOW ──▶ CLOSED/IDLE
                │
快讯 A/B ───────┴──▶ COOLDOWN ──▶ CLOSED/IDLE
（若已有 IN_WINDOW，COOLDOWN 仍持久化，bus phase 仍以 IN_WINDOW 为准）
```

**默认配置要点**：`enabled=true`、`enforce_risk=true`、`fail_closed=false`、`cancel_open_orders=true`、`position_action=none`、`vol_release_enabled=false`、`lease_ttl_sec=120`、`lease_heartbeat_sec=30`、`cooldown_min_a=30`、`cooldown_min_b=15`、`merge_gap_min=15`。

---

## 5. API 与前端

### 5.1 REST（相对 v1.0.6 增量）

| 方法 / 路径 | 能力 |
| --- | --- |
| `GET /api/news/state` | SharedBus 新闻态（phase / constraints / lease / symbols） |
| `GET /api/news/calendar` | 日历查询 |
| `GET /api/news/week-summary` | 近 7 天 A/B 摘要 |
| `GET /api/news/feed` | 快讯列表 |
| `POST /api/news/feed/manual` | 控制台粘贴入库（无 HMAC；可开 COOLDOWN） |
| `GET /api/news/confirm` | ETF / FedWatch 等 |
| `GET /api/news/windows/active` | 活动窗 + 剩余时间 + merged/extensions |
| `POST /api/news/windows/{id}/release` | 人工解除（必填 reason） |
| `GET /api/news/trust` | data_trust + 源健康 |
| `GET/PUT /api/news/settings` | 配置；GET **不回显**明文 `webhook_secret`（仅 masked / configured） |
| `POST /api/news/settings/webhook-secret/rotate` | 轮换密钥（响应中一次性回显明文） |
| `POST /api/news/events` | 手动创建事件（必填 scope） |
| `POST /api/news/calendar/import` | CSV 上传 |
| `POST /api/news/calendar/seed-templates` | 刷新内置模板 |
| `POST /api/news/webhook/ingest` | 外部推入：HMAC + 限流；A/B → COOLDOWN |
| `GET /api/metrics/news-intel` | 拦截/撤单/lease/恢复计数 |
| `GET /health/ready` | **+ `news_intel`**：phase / data_trust / lease_ok / enforce_risk |
| `GET /api/trading/overview` | **+ `news_intel` 摘要** |

**Webhook 请求头（密钥已配置时必填）**

| Header | 说明 |
| --- | --- |
| `X-NewsIntel-Timestamp` | Unix 秒；与服务器差 ≤300s |
| `X-NewsIntel-Nonce` | ≤128 字符；TTL 内不可复用 |
| `X-NewsIntel-Signature` | `sha256=` + `HMAC_SHA256(secret, "{ts}.{nonce}." + raw_body)` |

Body：单条 JSON（`title` 必填；可选 `body`/`url`/`published_at`/`source`）。

原有 `/api/trading|strategies|settings|metrics|runs|health` 能力不变。

### 5.2 前端（v1.0.7：五页）

1. **Dashboard**：同 v1.0.6；顶栏 **News** Tag（`IDLE|IN_WINDOW|COOLDOWN|STALE|…`）。  
2. **StrategyManager**：不变。  
3. **消息情报（`/news`）★**：日历、导入 CSV、手动事件、快讯粘贴、确认数据（标 EOD）、源健康、活动窗/人工解除、设置（含 reduce/tighten、vol、merge、冷静期、Webhook 密钥轮换）。  
4. **TradeLogs**：不变（News 审计可按 `NEWS_*` / `trigger_source` 过滤）。  
5. **SystemSettings**：不变；News 细项在 `/news` 设置卡片。

---

## 6. 运行边界

同 v1.0.6，并补充：

1. NewsIntel 出网：日历/确认源（Farside、CME 探活等）；失败可降级，不得拖垮交易主链路。  
2. 首版标的：**仅 Gate 合约白名单**；黄金/外盘 Deferred。  
3. 不承诺「抢新闻成交」；定位为**风险事件管理**。  
4. Webhook：HMAC-SHA256 + ±5min 时间戳 + nonce；body≤64KB；默认 60/min；密钥未配置时允许本机无签名。  
5. 前端禁止对快讯正文使用 `dangerouslySetInnerHTML`。  
6. 人工 `release` 必填 `reason`。

---

## 7～9. 订单 / 资金安全 / Gate API

同 v1.0.6。增量：

- 事件窗撤单必须走开仓单/保护单分类；保护单路径与 `auto_size=close_*`、`position_stops` 对齐。  
- `position_action=reduce` 必须 `reduceOnly` + 意图日志 + 幂等键。  
- `position_action=tighten` 只允许收紧、不得放松；重挂走保护单流程。  
- COOLDOWN **禁止**触发撤单 / reduce / tighten。

---

## 10. 风控参数表

继承 v1.0.6 全表。**NewsIntel 追加（存 `ni_settings`，键名在代码中无前缀）**：

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `enabled` | true | 模块总开关 |
| `enforce_risk` | true | 正常窗强制约束 |
| `fail_closed` | false | 无日历数据时是否禁开 |
| `pre_alerts_min` | [30,15,5] | 进窗前提醒（分钟） |
| `a_window_before_min` | 30 | A 级窗前 |
| `a_window_after_min` | 60 | A 级窗后 |
| `b_max_leverage` | 3 | B 级 / B-COOLDOWN 杠杆上限 |
| `cancel_open_orders` | true | 进窗撤开仓单 |
| `position_action` | none | `none` / `reduce` / `tighten` |
| `reduce_ratio` | 0.5 | 减仓比例 |
| `slippage_guard_before_sec` | 60 | 公布前市价禁开带 |
| `slippage_guard_after_sec` | 120 | 公布后市价禁开带 |
| `cooldown_min_a` | 30 | A 级快讯冷静期（分钟） |
| `cooldown_min_b` | 15 | B 级快讯冷静期（分钟） |
| `merge_gap_min` | 15 | 日历窗合并间隔；`≤0` 关闭合并 |
| `vol_release_enabled` | false | 波动率延长出窗 |
| `vol_release_multiple` | 1.5 | ATR 相对基线回落倍数 |
| `window_extend_min` | 15 | 每次延长分钟 |
| `window_max_extensions` | 3 | 最多延长次数 |
| `atr_timeframe` | 5m | tighten / vol 用 |
| `atr_period` | 14 | ATR 周期 |
| `lease_ttl_sec` | 120 | lease TTL |
| `lease_heartbeat_sec` | 30 | 续约周期 |
| `webhook_secret` | — | HMAC 密钥（GET 不回显明文） |
| `webhook_max_bytes` | 65536 | body 上限 |
| `webhook_rate_per_min` | 60 | 推入限流 |
| `etf_outflow_alert_usd` | 5e8 | ETF 净流出告警 |
| `fedwatch_jump_pct` | 10 | 概率跳变告警阈值（探活阶段） |
| `stale_after_hours` | 6 | 源过期 → UNAVAILABLE 阈值 |
| `tick_sec` | 5 | Runtime tick |

---

## 11. 回测与评估

同 v1.0.6。  
**v1.0.7 未做**：回测结果叠加事件窗标记 / 「避开事件窗」对比回测（仍属后续项）。

---

## 12. 告警与运维

### 12.1 告警事件（增量）

| 事件 | 级别 | 来源 |
| --- | --- | --- |
| `window.enter` / `window.exit` | P0 / P1 | EventWindow |
| `window.merged` | P1 | EventWindow |
| `window.extend` | P1 | vol_release |
| `calendar.pre_alert` | P1 | EventWindow |
| `news.high_severity` | P0/P1 | Cooldown（A/B） |
| `trust.degraded`（STALE/UNAVAILABLE） | P1 / P0 | Runtime |
| `lease.expired` | P0 | Runtime |
| `WINDOW_RECOVERY_FAILED` | P0 | Runtime |
| `UNPROTECTED_ORDERS` | P0 | 撤单失败 |
| `news_intel.order_class_unknown` | P1 | 订单分类 |
| `news_intel.clock_skew` | P0 | TimeSync |
| `etf.flow_alert` | P1 | Confirm |
| `fedwatch.jump` | P1 | Confirm（概率解析后续加深） |

### 12.2 运维

同 v1.0.6 watchdog。另：`/api/metrics/news-intel` 观察 `blocks_total`、`cancels_total`、`lease_expired_total`、`recovery_fail_total`。

启动：`.\start-backend.ps1` / `.\start-frontend.ps1`（仅 `127.0.0.1`）。

---

## 13. 测试矩阵（增量）

| 场景 | 方式 | 通过标准 |
| --- | --- | --- |
| 导入/模板 FOMC 双锚点 | CSV / API | 窗界 = decision−30m → press+60m |
| IN_WINDOW + scope=ALL | 开仓试运行 | 100% `NEWS_WINDOW_BLOCK` |
| 进窗撤本地开仓单 | Dry-Run 挂单 | 2s 内 CANCELLED；保护单保留 |
| `position_action=reduce` | Dry-Run 有仓 | 意图 + reduceOnly 订单；幂等不双减 |
| `position_action=tighten` | Dry-Run 有仓+K线 | 止损只收紧；无 ATR 则跳过 |
| 窗口合并 | 两窗间隔 &lt; gap | survivor 保留；`merged_from` 可查；COOLDOWN 不并入 |
| vol_release | 开开关 + 高 ATR | 到点延长 ≤N 次；回落后关闭 |
| 恢复失败 | 故障注入 | 强制禁开至 `release(reason)` |
| lease 过期 | 停心跳模拟 | 不放行；P0 |
| 快讯 A → COOLDOWN | `/feed/manual` 被盗标题 | phase=COOLDOWN；block=true；cancel=false |
| 「否认被盗」 | 粘贴入库 | severity=C；不开 COOLDOWN |
| Webhook 无密钥 | 明文 POST | 200（本机开发） |
| Webhook 有密钥未签名 | POST | 401 `WEBHOOK_HEADERS_MISSING` |
| Webhook 签名正确 | HMAC POST | 入库并可开 COOLDOWN |
| Webhook nonce 重放 | 同头再发 | 401 `WEBHOOK_NONCE_REPLAY` |
| ETF 源失败 | 断网 | trust 降级；已有窗不消失 |

完整用例见 `docs/NewsIntel-v1.1.md` §9。

---

## 14. 验收要点（v1.0.7）

在 v1.0.6 验收全部通过前提下，另需：

1. 后端启动后 NewsIntel Runtime 存活；`/health/ready` 含 `news_intel`。  
2. `/news` 可展示日历；可导入 `docs/news_calendar_sample.csv` 或 `docs/news_calendar_2026w50.csv`。  
3. 手动创建当前时段 A 级事件 → 顶栏 `News: IN_WINDOW` → 策略开仓被拦截。  
4. 人工解除须填 reason；解除后可恢复开仓（在其它红线允许时）。  
5. ETF/FedWatch 至少一侧曾成功，或源健康可见失败（不得静默）。  
6. Dry-Run 下进窗不触发真实交易所撤单；reduce/tighten 仅本地意图/保护单路径。  
7. 粘贴「被盗」类快讯 → `COOLDOWN`；「否认被盗」不进窗。  
8. 轮换 Webhook 密钥后，未签名推入 401；带正确 HMAC 可入库。  
9. 服务仍仅听 `127.0.0.1`；无 MCP。

---

## 15. 实现落地对照

| 能力 | 状态 |
| --- | --- |
| v1.0.6 全部已勾选项 | ✅ 继承 |
| NewsIntel Runtime / 模板 / CSV | ✅ |
| 本周真实 FOMC CSV（2026w50） | ✅ |
| 事件窗持久化 + 重启重建 | ✅ |
| RiskGuard News 插入点 | ✅ |
| 进窗撤开仓单（分类） | ✅ |
| `position_action=reduce` Dry-Run | ✅ |
| `position_action=tighten` ATR | ✅ |
| 窗口合并 `merge_gap_min` | ✅（不含 COOLDOWN） |
| 波动率延长出窗 `vol_release` | ✅ |
| lease 心跳 / 过期保持 | ✅ |
| Ready / Overview / Metrics | ✅ |
| 前端 `/news` + 顶栏 Tag | ✅ |
| COOLDOWN 突发链路 A/B | ✅ |
| Webhook HMAC + 轮换密钥 | ✅ |
| FedWatch 真实概率解析 | ⚠️ 探活；完整跳变后续加深 |
| 快讯人工复核队列 | ⏸ 后续 |
| 回测事件窗标记 / 避开对比 | ⏸ 后续 |
| `GOLD_FLOW` 外盘通道 | ⏸ Deferred |

---

## 16. 迁移与开箱

1. 自 v1.0.6 升级：拉取代码 → `pip install -r requirements.txt`（含 `python-multipart`）→ 重启后端（`create_all` 建 `ni_*` 表）。  
2. 打开「消息情报」→「刷新模板」或导入 `docs/news_calendar_sample.csv` / `docs/news_calendar_2026w50.csv`。  
3. 建议先 Dry-Run：创建一个临近的 A 级手动事件，确认开仓拦截后再考虑实盘 `enforce_risk`。  
4. 需要外部推送时：在 `/news` 设置中「生成/轮换密钥」，保存后按 §5.1 签名调用 `/api/news/webhook/ingest`。  
5. 专项细节与 Fail-Safe 矩阵：读 `docs/NewsIntel-v1.1.md`。  
6. 原有冒烟：`scripts/smoke_followups.py`；News 可用「手动事件 / 快讯 + run-once」验证拦截。

---

## 附 A：上线三阶段（同 v1.0.6）

纸面 → Testnet → Live 小资金 → 加资金。  
**任何阶段出现「有仓无止损」或「对账漂移」，立刻回退一级。**  
**事件窗期间禁止为了「抢行情」关闭 `enforce_risk` 却不人工值守。**

---

## 附 B：与 NewsIntel 专项文档的关系

| 文档 | 角色 |
| --- | --- |
| `Gate-v1.0.7.md` | 宿主系统总 PRD；集成点、验收、目录、风控顺序 |
| `docs/NewsIntel-v1.1.md` | 消息面模块行为规格（状态机、Fail-Safe、字段、里程碑） |
| `docs/news_calendar_2026w50.*` | 本周 FOMC 样例日历 |
| `xw.md` | 原始素材（非实现依据） |

冲突时：**资金安全与宿主红线 > Gate-v1.0.7 > NewsIntel 专项细节偏好**。

---

## 附 C：HMAC 签名示例（Python）

```python
import hashlib, hmac, json, time, uuid, urllib.request

secret = "<from rotate endpoint>"
body = json.dumps({"title": "ETH hack exploit confirmed", "source": "ext"}, ensure_ascii=False).encode()
ts, nonce = str(int(time.time())), uuid.uuid4().hex
sig = hmac.new(secret.encode(), f"{ts}.{nonce}.".encode() + body, hashlib.sha256).hexdigest()
req = urllib.request.Request(
    "http://127.0.0.1:8000/api/news/webhook/ingest",
    data=body,
    method="POST",
    headers={
        "Content-Type": "application/json",
        "X-NewsIntel-Timestamp": ts,
        "X-NewsIntel-Nonce": nonce,
        "X-NewsIntel-Signature": f"sha256={sig}",
    },
)
print(urllib.request.urlopen(req).read().decode())
```
