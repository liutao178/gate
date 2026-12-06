# 产品与技术需求文档（PRD）：智能体量化交易系统（Gate 直连 · 单通道编排）

**版本：v1.0.8（全量修订：v1.0.7 全部已知漏洞的修复稿）**
**修订日期：2026-12-06**
**文件名：`Gate-v1.0.8.md`（与内容版本一致）**
**继承：`Gate-v1.0.6.md` 全部业务约束、资金安全红线与已落地能力；`Gate-v1.0.7.md` 的 NewsIntel 集成架构（本稿在其上修漏洞，不推翻架构）。**
**专项 PRD：`docs/NewsIntel-v1.2.md`（本稿要求同步升级；v1.1 与本稿冲突处以本稿为准）**
**代码版本：`main.py` / README / 前端页脚 = `1.0.8`**

---

## 0. 文档关系与继承

| 文档 | 角色 |
| --- | --- |
| `Gate-v1.0.8.md` | 宿主总 PRD；**本稿为唯一权威**，与专项文档冲突时以本稿为准 |
| `docs/NewsIntel-v1.2.md` | 消息面模块行为规格（需按 §13 的 delta 同步） |
| `Gate-v1.0.6.md` | 交易编排、资金安全、对账、回测基线（未变更部分继续引用） |
| `xw.md` | 原始素材（非实现依据） |

**继承但未在本稿重述的**：订单状态机、意图日志先写后发、无保护窗口 ≤3s、有仓必有止损、PrivateFeed 对账、GateClient 限流与 `auto_size`、AI 超时/熔断、`127.0.0.1` 单机约束。

---

## 1. 变更摘要

### 1.1 v1.0.7 → v1.0.8 修订清单

**P0（防护失效 / 反向伤害）**

| # | v1.0.7 的问题 | v1.0.8 修法 | 位置 |
| --- | --- | --- | --- |
| P0-1 | COOLDOWN「不撤单」→ 挂单穿透 | COOLDOWN 也撤系统开仓单；仍不 reduce / 不 tighten | §5.6 |
| P0-2 | 用 phase 优先级代替约束合并 → A 级被 B 级降级 | 新增**约束合并引擎**，`phase` 仅用于展示；约束一律「取更严」 | §5.2 |
| P0-3 | 未写死「News 只作用于开仓」→ 可能拦住平仓/止损 | RiskGuard 拆**开仓路径 / 平仓路径**；平仓路径无条件跳过 News | §5.1 |
| P0-4 | 撤单范围未限定归属 → 误撤用户手动单 / 外部单穿透 | 订单归属与分类（系统/外部/未知）三态 + 明确处置矩阵 | §5.4 |
| P0-5 | 未知类型订单「不撤」→ 防护漏一类；tighten 撤旧挂新无保护窗 | 未知单：不撤 + 本地止损接管 + P0；tighten 强制 ≤3s 无保护窗 | §5.4、§5.5 |

**P1（减仓不足 / 假放行 / 被噪音停摆）**

| # | 问题 | 修法 | 位置 |
| --- | --- | --- | --- |
| P1-1 | `reduce` 幂等键挡住部分成交后的重试 | 改为**目标持仓量幂等**（`ni_reduce_progress` 表 + 进度重算） | §5.5 |
| P1-2 | 启动顺序/lease 未定义；过期窗口未清理 | 固定启动序列 + lease 先写后 Ready + 每日归档清理 | §5.7 |
| P1-3 | 时钟偏移 5–30s 时窗口边界错位 | 三级偏移处置（正常 / 单调时钟推算 / 拒绝启动） | §5.8 |
| P1-4 | `/feed/manual` 无认证 → 本机伪造 A 级新闻 DoS | 本机 token + 同源校验 + 限流；无 token 一律 401 | §5.9 |
| P1-5 | 关键词误报无复核、无抑制 | 复核队列 + 同关键词 24h 抑制 + confidence 门槛 | §5.6 |
| P1-6 | CSV 无时区约定 → 导入错 1 小时 | 强制 `timezone` 列（IANA），缺失即拒绝导入 | §5.3 |
| P1-7 | `enforce_risk=false` 的语义模糊 | 定义为「只告警、全部防守动作关闭」，UI 明确提示 | §5.1 |
| P1-8 | 回测事件窗标记未做 → 无法证明价值 | 本版**必做**：窗过滤回测 + 对比报告 | §8 |
| P1-9 | 未知/外部单占比无指标 | 新增 `unknown_order_ratio` / `foreign_order_total` | §9 |

**P2（默认值与一致性）**

| # | 问题 | 修法 |
| --- | --- | --- |
| P2-1 | `reduce_ratio=0.5` 过激 | 默认 **0.3**，且切到 `reduce` 需二次确认 |
| P2-2 | FedWatch「探活」却挂参数/告警 | 标 `experimental`，不进验收；解析未完成不产生告警 |
| P2-3 | nonce TTL/清理未定义；HMAC 非常量时间 | TTL 10 分钟 + 每日清理；`hmac.compare_digest` |
| P2-4 | 密钥明文存储未声明 | 明文存 `ni_settings`，显式声明威胁模型 + 文件 ACL 要求 |
| P2-5 | 缺误拦率/窗口时长指标 | 新增 `blocked_manual_open_total`、`window_duration_total` |
| P2-6 | 文档版本漂移 | 统一为 `NewsIntel-v1.2` / 代码 `1.0.8` |
| P2-7 | A 级窗内「杠杆是否自动降」未说明 | 显式声明：**不主动降杠杆**（避免强平），只禁开 |

### 1.2 回归项（实现时逐条验证）

> 这 13 条是 v1.0.7 的已知缺陷，§10 测试矩阵中每条都有对应用例，未通过不得发布。

---

## 2. 目标与架构

### 2.1 目标

7×24 自动交易：确定性指标 + AI 过滤 + 硬风控 + Gate 执行，并在高冲击事件前后默认偏防守。

**第一优先级不是收益，是「任何单点故障都不会造成不可控亏损」。**
**消息面只提供环境态与防守约束，从不生成开仓方向；AI 不得替代事件窗硬风控。**

### 2.2 架构（与 v1.0.7 相同，新增合并引擎与双路径）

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
│                            │                ▲ 开仓路径/平仓路径   (REST)   │
│                            └────────────────┼───────────────────────┘    │
│                                             │                            │
│  NewsIntelRuntime                           │                            │
│    ├─ CalendarSync / Templates / CSV        │                            │
│    ├─ EventWindowManager (进/出窗 · merge · vol · reduce/tighten)        │
│    ├─ Cooldown（A/B，**含撤开仓单**）        │                            │
│    ├─ ConstraintMerge（**合并引擎：取更严**）│                            │
│    ├─ WebhookGuard / ManualGuard            │                            │
│    └─ Confirm adapters ──▶ SharedBus.news_intel ──▶ RiskGuard            │
│                                                                          │
│   PrivateFeed / Reconciler / Notifier / TimeSync / Backtest              │
│                    SQLite + SharedBus                                     │
└──────────────────────────────────────────────────────────────────────────┘
```

### 2.3 运行要点

1. 事件窗/COOLDOWN 边界一律用 `TimeSync.now()`（三级偏移处置见 §5.8）。
2. News 约束**纯内存读取**（<5ms），读失败 → `NEWS_BRIDGE_ERROR` 偏严。
3. 宏观事件默认 `scope=ALL`；币种事件 `SYMBOL` / `SYMBOL_SET`；`ALL` 仅覆盖交易白名单内 symbol。
4. lease 由 Runtime 心跳续约（30s）；过期**保持最后约束**并 P0，不静默放行。
5. **约束合并结果唯一**，`phase` 仅用于展示（§5.2）。
6. ETF 净流为 T+1 EOD，**禁止用于盘中硬风控**。
7. 消息面从不直接开仓；`risk_bias` 仅展示。

---

## 3. 技术栈与目录

技术栈同 v1.0.6（增量依赖 `python-multipart`）。

```
gate-boot/
├── backend/app/
│   ├── core/
│   │   ├── risk_guard.py               # + 开仓/平仓双路径
│   │   ├── gate_client.py              # + cancel_entry_orders(system-only)
│   │   └── news_intel/
│   │       ├── runtime.py              # tick / lease / trust / 恢复 / 清理
│   │       ├── event_window.py         # 进/出窗 · merge · vol
│   │       ├── cooldown.py             # A/B · 含撤单 · 抑制规则
│   │       ├── constraint_merge.py     # ★ 新增：约束合并引擎
│   │       ├── order_classify.py       # 系统/外部/未知 三态
│   │       ├── position_actions.py     # reduce(目标量幂等) / tighten(无保护窗)
│   │       ├── reduce_progress.py      # ★ 新增
│   │       ├── webhook_security.py     # HMAC + nonce + 限流
│   │       ├── manual_guard.py         # ★ 新增：本机 token + 同源
│   │       ├── window_merge.py
│   │       ├── risk_bridge.py
│   │       ├── calendar_sync.py        # CSV（强制 timezone 列）
│   │       ├── templates.py / taxonomy.py
│   │       ├── settings_store.py / defaults.py
│   │       └── adapters/{etf_flow,fedwatch}.py
│   ├── api/news_intel.py
│   └── backtest/news_filter.py         # ★ 新增：窗过滤回测
├── docs/NewsIntel-v1.2.md
├── Gate-v1.0.8.md
└── …
```

---

## 4. 数据模型

### 4.1 继承表（v1.0.6）

`strategies`、`positions`、`trade_orders`、`trade_fills`、`audit_logs`、`strategy_runs`、`system_settings`、`order_intents`、`position_stops`、`strategy_metrics`、`alerts`、`reconciliation_runs`。

### 4.2 NewsIntel 表

| 表 | 用途 | 本稿变更 |
| --- | --- | --- |
| `ni_calendar_events` | 日历/模板/导入事件（含 `decision_at`/`press_at`、scope、`timezone`） | + `timezone` 非空 |
| `ni_window_state` | 事件窗/COOLDOWN 持久化 | + `kind`(WINDOW/COOLDOWN)、`archived_at` |
| `ni_constraint_snapshots` | 进窗规则快照 + lease | 不变 |
| `ni_news_items` | 快讯（severity/category/scope/confidence） | + `confidence`、`review_status` |
| `ni_confirm_metrics` | ETF/FedWatch（`as_of`/`is_eod`） | 不变 |
| `ni_source_health` | 源健康 | 不变 |
| `ni_settings` | News 配置（含 `webhook_secret`、`manual_token`） | + `manual_token` |
| `ni_raw_payload` | 原始审计 | 不变 |
| **`ni_reduce_progress`** | **新增**：`window_id, position_key, target_qty, filled_qty, status, updated_at` | P1-1 |
| **`ni_nonce`** | **新增**：`nonce, seen_at`（TTL 10min，每日清理） | P2-3 |
| **`ni_order_class`** | **新增**：`order_id, class(SYSTEM_ENTRY/SYSTEM_PROTECT/FOREIGN/UNKNOWN), decided_at` | P0-4 |

审计：`audit_logs.trigger_source=NEWS_INTEL`，事件含进窗/出窗/合并/延长/减仓进度/收紧/COOLDOWN/撤单/解除/信任降级。

---

## 5. 核心模块

### 5.1 RiskGuard：双路径与检查顺序（P0-3、P1-7）

**开仓路径（包含"开仓意图"的一切请求）**

```
急停
→ 对账状态 / 行情过期
→ 约束读取（纯内存）失败 → NEWS_BRIDGE_ERROR（偏严）
→ 事件窗/COOLDOWN 合并约束：block_new_entries → NEWS_WINDOW_BLOCK
                              max_leverage 超限     → NEWS_LEVERAGE_CAP
                              lease 过期            → NEWS_LEASE_EXPIRED
                              恢复失败锁            → NEWS_RECOVERY_FAIL_CLOSED
                              trust 不可信+fail_closed → NEWS_TRUST_FAIL_CLOSED
→ 幂等(intent)
→ 白名单 → 价格合法性 → 资金费率
→ 敞口/杠杆/日单量 → 冷却/日亏/连亏
→ AI 预算/熔断
→ 止损距离 → 仓位反算 → 下单
```

**平仓路径（平仓 / 减仓 / 止损 / 保护单 / 撤单）**

```
急停（Kill Switch 仍优先）
→ 直接放行
```

**硬规则（必须写进代码注释与测试）**：

- News 约束**只作用于开仓路径**；平仓路径**不得**查询 News 约束。
- `enforce_risk=false`：只发告警，禁用一切防守动作（禁开/撤单/reduce/tighten/slippage），UI 顶栏显示 `News: ALERT ONLY`。
- `slippage_guard` 仅作用于市价**开仓**；平仓/止损不受限。

**拒绝码**（新增/调整）

| 码 | 触发 | 备注 |
| --- | --- | --- |
| `NEWS_WINDOW_BLOCK` | A 级窗 / A 级 COOLDOWN / slippage 带内市价开仓 | 主拦截 |
| `NEWS_LEVERAGE_CAP` | B 级窗 / B 级 COOLDOWN 杠杆超限 | |
| `NEWS_RECOVERY_FAIL_CLOSED` | 窗口重建失败 | 人工解除前持续 |
| `NEWS_LEASE_EXPIRED` | lease 过期 | 保持最后约束 |
| `NEWS_TRUST_FAIL_CLOSED` | `UNAVAILABLE` 且 `fail_closed=true` | |
| `NEWS_BRIDGE_ERROR` | 约束读取异常 | 偏严 |
| `NEWS_MANUAL_AUTH_REQUIRED` | 手动推入无 token | 新增 |

### 5.2 约束合并引擎（P0-2，核心）

**原则：`phase` 只决定 UI 文案，风控只看合并后的约束。**

```python
def merge_constraints(active: list[Constraint]) -> Constraint:
    return Constraint(
        block_new_entries  = any(c.block_new_entries for c in active),
        cancel_open_orders = any(c.cancel_open_orders for c in active),
        slippage_guard     = any(c.slippage_guard for c in active),
        max_leverage       = min((c.max_leverage for c in active if c.max_leverage), default=None),
        position_action    = strictest_action(c.position_action for c in active),
        window_id          = active[0].window_id if active else None,
        lease_expires_at   = min(c.lease_expires_at for c in active),
        sources            = [c.source for c in active],
    )
```

**约束严格度排序**：`none < tighten < reduce`；`block` 永远压过 `leverage cap`；`cancel` 压过 `不 cancel`。

**合并矩阵（必须实现为表驱动测试）**

| 场景 | 合并结果 |
| --- | --- |
| B 级窗（杠杆帽 3x） + A 级 COOLDOWN（禁开） | **禁开 + 撤单**（A 胜） |
| A 级窗（禁开） + C 级事件 | 禁开 + 撤单 |
| A 级窗 + A 级 COOLDOWN | 禁开 + 撤单 + `position_action` 取窗的值（COOLDOWN 不触发存量动作） |
| 仅 A 级 COOLDOWN | 禁开 + 撤单，**不 reduce / 不 tighten** |
| 两个 B 级窗，杠杆帽 3x / 5x | 3x |
| 全部过期 | 无约束，`IDLE` |

`phase` 展示优先级：`IN_WINDOW > COOLDOWN > ALERTING > IDLE`，**但不参与任何判断**。

### 5.3 日历与 CSV（P1-6）

- CSV 必填列：`date,time,timezone,title,severity,category,scope`。
- `timezone` 必须是 IANA 名称（`Asia/Shanghai`、`America/New_York`）；缺失或非法 → **整批拒绝导入**，返回行号与原因。
- 导入后统一转 UTC 存储，展示层转本地。
- 模板事件必须 `reference_only=true` + `source_url`；`reference_only` 事件不参与 `slippage_guard`（无精确时刻）。
- FOMC 双锚点：`decision_at` 与 `press_at` 都存在才用 `[decision−before, press+after]`；缺 `press_at` → 退化为 `[decision−before, decision+after]` 并告警。

### 5.4 订单归属与撤单（P0-4、P0-5）

**三态分类**

| 类别 | 判定 | 处置 |
| --- | --- | --- |
| `SYSTEM_ENTRY` | `order_intents` 有记录，且非 `reduceOnly`、非 `auto_size=close_*`、不在 `position_stops` | **撤** |
| `SYSTEM_PROTECT` | 匹配 `position_stops.protection_order_id` 或 `reduceOnly` 或 `auto_size=close_*` | **保留** |
| `FOREIGN` | 无 `order_intents` 记录 | 按 `foreign_order_policy`（默认 `report`：只告警不撤） |
| `UNKNOWN` | 系统单但类型无法判定 | **不撤** + 本地止损接管 + P0 告警 |

**UNKNOWN 的安全论证**（写进代码注释）：

- 若它是开仓单而未撤 → 可能窗口内开仓，损失受单笔风险上限约束；
- 若它是保护单而被误撤 → 裸仓，损失无上限；
- 因此**误撤的代价远大于漏撤**，选择"不撤 + 本地接管 + 告警"，并靠 `unknown_order_ratio` 指标驱动修复分类器。

**撤单执行**

1. 只对 `scope` 命中的 symbol 执行；
2. 撤单失败重试 3 次（500ms 间隔）→ 仍失败 → P0 `UNPROTECTED_ORDERS`；
3. 撤单期间开仓已冻结（先置位）；
4. Dry-Run：本地 DB 标 `CANCELLED`，不打真实接口；
5. 撤单与 `position_action` 都由**幂等**保护，重启重放安全。

### 5.5 存量动作：reduce / tighten（P0-5、P1-1）

**reduce（目标量幂等）**

- 幂等键：`(window_id, position_key, target_qty)`，而非一次性 `ni-rd-*`。
- 流程：读当前仓位 → 计算 `target_qty = floor(pos × (1 − reduce_ratio))` → 写 `ni_reduce_progress` → 下发 `reduceOnly` 意图（走意图日志）→ 每笔成交更新 `filled_qty` → **达到目标才置 DONE**。
- 部分成交/失败：下次 tick 重新计算剩余量继续减，不会因幂等被挡住。
- 超过 `reduce_retry_max`（默认 5）仍失败 → P0 告警 + 标记 `REDUCE_STUCK`。

**tighten（无保护窗口）**

- 只收紧不放松：目标止损 = `min(当前止损, 入场价 ∓ 1.0×ATR(5m,14))`；若已满足则**跳过**（幂等）。
- 执行：撤旧保护单 → **立即**挂新保护单 → 期间由 `StopMonitor` 本地接管；
- 3s 内新保护单未确认 → 回滚（撤销新单、重挂旧止损）+ P0 告警；
- 无 K 线/ATR 不可用 → 跳过并告警，不得瞎收紧。

### 5.6 COOLDOWN（P0-1、P1-5）

| 等级 | 禁开 | 撤系统开仓单 | 存量动作 | slippage |
| --- | --- | --- | --- | --- |
| A（默认 30m） | ✅ | ✅ | ❌ | ❌ |
| B（默认 15m） | ❌（仅杠杆帽 `b_max_leverage`） | 可配 `cooldown_b_cancel`（默认 false） | ❌ | ❌ |

**抑制规则（P1-5）**

- 关键词必须带 `confidence`；`confidence < medium` 只入库不触发 COOLDOWN。
- 同一关键词 24h 内触发 ≥3 次 → 自动降级为"仅告警"，并进入人工复核队列。
- 复核队列：`review_status = pending/valid/false_positive`；标为 `false_positive` 的词条自动加入软屏蔽（可恢复）。
- 「否认/未发生」极性规则继承（"否认被盗" → C，不触发）。

### 5.7 lease、重启与清理（P1-2）

**启动顺序（固定）**

```
1. 获取实例锁
2. TimeSync 校准（偏移 >30s → 拒绝启动）
3. 加载 ni_window_state（仅 end > now）
4. 写 lease（TTL 120s）
5. Runtime 启动心跳（30s）
6. 重放未完成处置（幂等）
7. 标记 Ready
```

**关键**：**lease 必须先于 Ready 写入**；否则 Ready 到首个心跳之间存在假放行窗口。

**重建规则**

- 仅取 `end > now` 且 `archived_at IS NULL` 的窗口；过期记录由每日 03:00 清理任务归档。
- 重建失败（库不可读/时间不明）→ `IN_WINDOW + scope=ALL` + P0，人工 `release` 前持续。
- 重放进窗处置必须幂等（撤单按分类、reduce 按目标量、tighten 按是否已满足）。

**lease 卡死恢复**

- 心跳停止 → 120s 后 lease 过期 → 保持约束 + P0；
- Runtime 由 watchdog 重启后自动续约；若 10 分钟未恢复 → 提示人工（`/news/windows/{id}/release` 或修复源）。

### 5.8 时钟偏移三级处置（P1-3）

| 偏移 | 处置 |
| --- | --- |
| < 5s | 正常，直接用 `TimeSync.now()` |
| 5–30s | 用 **`monotonic` + 最近校准点推算**的时钟判窗口边界，同时 P2 告警 |
| > 30s | 拒绝启动（继承宿主规则） |

### 5.9 Webhook 与手动推入安全（P1-4）

**Webhook**（外部）：HMAC-SHA256 `sha256=` + `timestamp.nonce.body`，±300s，nonce 10 分钟内不可复用（`ni_nonce` 表 + 每日清理），body ≤64KB，60/min，**`hmac.compare_digest` 常量时间比较**。

**手动推入 `/api/news/feed/manual`**（本机控制台）

- 必须带 `X-NewsIntel-Local-Token`（启动生成，存 `ni_settings.manual_token`，前端由服务端注入，不落 localStorage）；
- 校验 `Origin` 为 `http://127.0.0.1:*` / `http://localhost:*`，无 `Origin` 的 curl 请求需带 token；
- 限流 10/min；
- 无 token → 401 `NEWS_MANUAL_AUTH_REQUIRED`；
- 手动条目 `source_trust=manual`，触发 COOLDOWN 时额外 P1 告警，便于事后追溯。

### 5.10 数据可信度

| 状态 | 判定 | 风控行为 |
| --- | --- | --- |
| `OK` | 日历源 <2×poll 且窗口完整 | 正常 |
| `STALE` | 超时但 <6h | 按最近已知窗口执行（不放宽）+ P1 |
| `UNAVAILABLE` | >6h / 首次无数据 | `fail_closed=true` 时禁开（`NEWS_TRUST_FAIL_CLOSED`）；否则仅 P0 告警 |

**禁止把"没有数据"当成"没有事件"。**

---

## 6. API 与前端

### 6.1 REST（相对 v1.0.7）

| 方法/路径 | 变更 |
| --- | --- |
| `GET /api/news/state` | + `merged_constraints`、`sources`、`phase`(展示用) |
| `GET /api/news/windows/active` | + `merged_from`、`extensions`、`reduce_progress` |
| `POST /api/news/windows/{id}/release` | 必填 `reason`；写审计；解除后 30s 内不自动重进同窗 |
| `POST /api/news/feed/manual` | **+ token/同源校验**，10/min |
| `POST /api/news/webhook/ingest` | + 常量时间比较、nonce 表 |
| `GET /api/news/review-queue` | **新增**：待复核快讯 |
| `POST /api/news/review-queue/{id}` | **新增**：标记 `valid/false_positive` |
| `POST /api/news/settings/manual-token/rotate` | **新增** |
| `GET /api/metrics/news-intel` | + `unknown_order_ratio`、`blocked_manual_open_total`、`window_duration_total`、`reduce_stuck_total` |
| `POST /api/backtest/run` | + `news_window_filter=off|exclude|only` |

### 6.2 前端

1. **Dashboard**：顶栏 `News:` Tag（含 `ALERT ONLY`）；事件窗倒计时。
2. **消息情报 `/news`**：日历（含时区列）、CSV 导入（校验结果）、快讯、**复核队列**、确认数据（标 EOD）、活动窗/解除、设置。
3. **设置页**：`reduce_ratio` 修改需二次确认弹窗；`enforce_risk` 关闭需输入 `CONFIRM NO-GUARD`。
4. 禁止 `dangerouslySetInnerHTML` 渲染快讯正文。

---

## 7. 风控参数表（NewsIntel 部分）

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `enabled` | true | 模块总开关 |
| `enforce_risk` | true | 关闭 = 只告警（全部防守动作停用） |
| `fail_closed` | false | 数据不可信时是否禁开 |
| `pre_alerts_min` | [30,15,5] | 进窗提醒 |
| `a_window_before_min` | 30 | A 级窗前 |
| `a_window_after_min` | 60 | A 级窗后 |
| `b_max_leverage` | 3 | B 级/B-COOLDOWN 杠杆帽 |
| `cancel_open_orders` | true | 进窗/进 A 级 COOLDOWN 撤系统开仓单 |
| `foreign_order_policy` | `report` | `report` / `cancel`（外部单） |
| `position_action` | none | `none/reduce/tighten`（仅 A 级窗） |
| `reduce_ratio` | **0.3** | 减仓比例（改动需二次确认） |
| `reduce_retry_max` | 5 | 减仓重试上限 |
| `slippage_guard_before_sec` | 60 | 公布前市价禁开 |
| `slippage_guard_after_sec` | 120 | 公布后市价禁开 |
| `cooldown_min_a` | 30 | A 级冷静期 |
| `cooldown_min_b` | 15 | B 级冷静期 |
| `cooldown_b_cancel` | false | B 级是否也撤单 |
| `cooldown_suppress_hits` | 3 | 同词 24h 触发降级阈值 |
| `merge_gap_min` | 15 | 窗口合并间隔；≤0 关闭 |
| `vol_release_enabled` | false | 波动率延长出窗 |
| `vol_release_multiple` | 1.5 | ATR 回落倍数 |
| `window_extend_min` | 15 | 每次延长 |
| `window_max_extensions` | 3 | 最多延长次数 |
| `atr_timeframe` / `atr_period` | 5m / 14 | tighten 与 vol |
| `lease_ttl_sec` | 120 | lease TTL |
| `lease_heartbeat_sec` | 30 | 续约周期 |
| `webhook_secret` | — | HMAC 密钥（GET 不回显） |
| `manual_token` | — | 本机手动推入 token（GET 不回显） |
| `webhook_max_bytes` | 65536 | body 上限 |
| `webhook_rate_per_min` | 60 | 推入限流 |
| `manual_rate_per_min` | 10 | 手动推入限流 |
| `etf_outflow_alert_usd` | 5e8 | ETF 净流出告警 |
| `fedwatch_jump_pct` | 10 | **experimental**，不参与验收 |
| `stale_after_hours` | 6 | UNAVAILABLE 阈值 |
| `tick_sec` | 5 | Runtime tick |
| `window_archive_hour` | 3 | 每日归档清理 |

---

## 8. 回测与评估（本版必做，P1-8）

- `POST /api/backtest/run` 新增 `news_window_filter`：
  - `off`：忽略事件窗（基线）；
  - `exclude`：窗内不开新仓（模拟本模块）；
  - `only`：只统计窗内（研究用）。
- 报告必须并列三组：收益、最大回撤、交易数、胜率、PF、**窗内样本占比**。
- 判定标准：`exclude` 相对 `off` 的**风险调整后收益不劣于基线**，且最大回撤有改善；否则默认 `position_action=none` 并提示用户。
- 结果写 `strategy_metrics`，可在 StrategyManager 对比。

---

## 9. 告警、指标与运维

### 9.1 新增/调整告警

| 事件 | 级别 |
| --- | --- |
| `window.enter` / `window.exit` | P0 / P1 |
| `window.merged` / `window.extend` | P1 |
| `calendar.pre_alert` | P1 |
| `news.high_severity` | P0(A) / P1(B) |
| `trust.degraded` | P1(STALE) / P0(UNAVAILABLE) |
| `lease.expired` | P0 |
| `WINDOW_RECOVERY_FAILED` | P0 |
| `UNPROTECTED_ORDERS` | P0 |
| `news_intel.order_class_unknown` | P0（本稿升级） |
| `news_intel.foreign_order_seen` | P1 |
| `news_intel.clock_skew` | P2(5–30s) / P0(>30s) |
| `news_intel.reduce_stuck` | P0 |
| `news_intel.manual_cooldown` | P1 |
| `etf.flow_alert` | P1 |

### 9.2 指标（`/api/metrics/news-intel`）

`blocks_total`(按拒绝码)、`cancels_total`、`cancel_fail_total`、`unknown_order_ratio`、`foreign_order_total`、`lease_expired_total`、`recovery_fail_total`、`reduce_stuck_total`、`blocked_manual_open_total`、`window_duration_total`、`cooldown_total`。

### 9.3 运维

- watchdog 60s 心跳检查；日志按天轮转 30 天；关键事件带 `client_order_id` / `window_id`。
- 每周演练：断网、杀进程、lease 卡死、`release` 误操作恢复。
- `webhook_secret` / `manual_token` 存 SQLite 明文：**威胁模型为本机单用户**，要求数据目录 ACL 仅当前用户可读；轮换周期建议 90 天。

---

## 10. 测试矩阵（全量）

| # | 场景 | 通过标准 |
| --- | --- | --- |
| 1 | FOMC 双锚点导入 | 窗界 = `decision−30m → press+60m` |
| 2 | CSV 缺 `timezone` | 拒绝导入 + 行号 |
| 3 | IN_WINDOW + scope=ALL | 100% `NEWS_WINDOW_BLOCK` |
| 4 | **A 级 COOLDOWN 触发** | 禁开 **且** 系统开仓单被撤；保护单保留 |
| 5 | **B 级窗 + A 级 COOLDOWN 并存** | 合并结果 = 禁开 + 撤单（不被降级） |
| 6 | **窗口内请求平仓** | 放行，不返回 News 拒绝码 |
| 7 | 撤单分类：系统开仓 / 系统保护 / 外部 / 未知 | 撤 / 保留 / 按 policy / 不撤+本地接管 |
| 8 | **reduce 部分成交后重试** | 继续减到目标量，最终 DONE |
| 9 | **tighten 撤旧挂新** | 3s 内新保护单确认；超时回滚并 P0 |
| 10 | 窗口合并（间隔 < gap） | survivor 正确，`merged_from` 可查，COOLDOWN 不并入 |
| 11 | vol_release 延长 | ≤N 次；回落即关闭 |
| 12 | **重启恢复** | 仅取未过期窗口；lease 先写后 Ready |
| 13 | **lease 过期** | 不放行 + P0；watchdog 重启后自动续约 |
| 14 | 恢复失败注入 | 强制禁开至 `release(reason)` |
| 15 | **时钟偏移 10s** | 单调时钟推算窗口，P2 告警；偏移 60s 拒绝启动 |
| 16 | **`/feed/manual` 无 token** | 401 `NEWS_MANUAL_AUTH_REQUIRED` |
| 17 | Webhook 无签名 | 401 `WEBHOOK_HEADERS_MISSING` |
| 18 | Webhook nonce 重放 | 401 `WEBHOOK_NONCE_REPLAY` |
| 19 | 「否认被盗」 | C 级，不触发 COOLDOWN |
| 20 | 同关键词 24h 触发 3 次 | 自动降级为告警 + 入复核队列 |
| 21 | `enforce_risk=false` | 全部防守动作停用，仅告警，Tag 显示 ALERT ONLY |
| 22 | ETF 源断网 | `data_trust` 降级；已有窗不消失 |
| 23 | 回测 `news_window_filter` 三模式 | 三组报告并列输出 |

---

## 11. 验收（行为指标）

| 指标 | 目标 |
| --- | --- |
| 窗口/COOLDOWN 内新开仓拦截率 | 100% |
| 窗口/COOLDOWN 内系统开仓单成交数 | 0 |
| 窗口内平仓被误拦次数 | 0 |
| 进窗到撤单完成 | < 2s |
| 事件入库到告警 | < 5s |
| 重启后窗口状态正确率 | 100%（20 次重启） |
| lease 过期后仍放行次数 | 0 |
| `unknown_order_ratio` | 0（Testnet 全量用例） |
| 数据源故障静默次数 | 0 |
| 关键词误报率 | < 10%（人工抽样 100 条） |
| 回测对比报告 | 三模式齐全，结论可复现 |

---

## 12. 迁移与开箱

1. 自 v1.0.7 升级：拉代码 → `pip install -r requirements.txt` → 重启后端（`create_all` 建 `ni_reduce_progress` / `ni_nonce` / `ni_order_class`）。
2. 首次启动会生成 `manual_token`，在 `/news` 设置页可见（仅本机），前端自动注入。
3. 导入日历前确认 CSV 有 `timezone` 列；旧样例需补列后重新导入。
4. 先 Dry-Run：手动建 A 级事件 → 确认「禁开 + 撤单 + 放行平仓」三条同时成立。
5. 需要外部推送：生成 webhook 密钥，按附录 C 签名调用。
6. 回归：跑 §10 全部 23 条用例 + `scripts/smoke_followups.py`。

---

## 13. NewsIntel 专项文档 delta（需同步到 v1.2）

本稿要求 `docs/NewsIntel-v1.2.md` 同步以下行为（否则以宿主为准）：

1. COOLDOWN 撤系统开仓单（A 级强制，B 级可配）。
2. 约束合并引擎与合并矩阵（§5.2）。
3. 开仓/平仓双路径；平仓不受 News 约束。
4. 订单三态分类与处置矩阵；UNKNOWN 不撤 + 本地接管。
5. reduce 目标量幂等；tighten 无保护窗。
6. 启动顺序、lease 先写后 Ready、每日归档。
7. 时钟三级处置。
8. 手动推入 token/同源/限流。
9. 关键词 confidence、抑制规则、复核队列。
10. 回测窗过滤三模式。

---

## 附录 A：约束合并伪代码

```python
def effective_constraints(now, symbol) -> NewsConstraints:
    active = [c for c in bus.news_intel.constraints if c.covers(symbol) and c.lease_expires_at > now]
    if not active:
        return NewsConstraints.none()
    return NewsConstraints(
        block_new_entries=any(c.block_new_entries for c in active),
        cancel_open_orders=any(c.cancel_open_orders for c in active),
        slippage_guard=any(c.slippage_guard for c in active),
        max_leverage=min((c.max_leverage for c in active if c.max_leverage), default=None),
        position_action=max((c.position_action for c in active), key=ACTION_RANK),
        window_id=active[0].window_id,
        lease_expires_at=min(c.lease_expires_at for c in active),
        sources=[c.source for c in active],
    )
```

## 附录 B：进窗处置（含 COOLDOWN）

```python
async def on_enter(ctx):                       # ctx: WINDOW 或 COOLDOWN
    bus.news_state.block_new_entries = True    # 1 冻结先行
    if ctx.cancel_open_orders:
        for o in gate.open_entry_orders(symbols=ctx.symbols):
            cls = classify(o)
            if cls == SYSTEM_ENTRY: await gate.cancel(o)          # 2 只撤系统开仓单
            elif cls == UNKNOWN:    await local_stop_takeover(o)  #    未知：本地接管+P0
            # SYSTEM_PROTECT / FOREIGN(report) → 跳过
    if ctx.kind is WINDOW and ctx.position_action == "reduce":
        await reduce_to_target(ctx)            # 3 目标量幂等
    elif ctx.kind is WINDOW and ctx.position_action == "tighten":
        await tighten_with_guard(ctx)          #    ≤3s 无保护窗
    await store_snapshot(merge_constraints(...))  # 4 合一快照
    await audit("news_intel.enter", ctx)        # 5 审计
```

## 附录 C：HMAC 签名示例

```python
import hashlib, hmac, json, time, uuid, urllib.request

secret = "<rotate endpoint 一次性回显>"
body = json.dumps({"title": "ETH hack exploit confirmed", "source": "ext"}, ensure_ascii=False).encode()
ts, nonce = str(int(time.time())), uuid.uuid4().hex
sig = hmac.new(secret.encode(), f"{ts}.{nonce}.".encode() + body, hashlib.sha256).hexdigest()

req = urllib.request.Request(
    "http://127.0.0.1:8000/api/news/webhook/ingest", data=body, method="POST",
    headers={
        "Content-Type": "application/json",
        "X-NewsIntel-Timestamp": ts,
        "X-NewsIntel-Nonce": nonce,
        "X-NewsIntel-Signature": f"sha256={sig}",
    },
)
print(urllib.request.urlopen(req).read().decode())
```

---

## 附 D：上线三阶段

纸面 → Testnet → Live 小资金 → 加资金。
**任何阶段出现「有仓无止损」「对账漂移」「窗口内平仓被拦」，立刻回退一级。**
**事件窗期间不得为了抢行情关闭 `enforce_risk`。**

---

## 附 E：实现对照（2026-12-06 落地状态）

| 项 | 状态 |
| --- | --- |
| P0-1 COOLDOWN A 撤系统开仓单 | ✅ `_enter_cooldown` |
| P0-2 约束合并引擎 | ✅ `constraint_merge.py` + 单测 |
| P0-3 开/平仓双路径 | ⚠️ 平仓路径本就不经 News（行为满足）；`evaluate_close` 尚未接入调用方，双路径未真正拆开 |
| P0-4 订单四态归属 | ✅ `classify_order_class` + `ni_order_class` |
| P0-5 UNKNOWN 不撤 + P0；tighten ≤3s 回滚 | ✅（UNKNOWN：不撤 + 本地止损接管 `local_stop_takeover` + P0；tighten 先本地接管再撤挂，3s 超时回滚；旧单撤销失败则中止且不重复挂单；回滚也失败 → `RECONCILIATION_REQUIRED`。故障注入：`tests/unit/test_tighten_rollback.py` 共 9 例，含变异验证） |
| P1-1 reduce 目标量幂等 | ✅ `ni_reduce_progress` |
| P1-2 lease 先写后 Ready / 每日归档 | ✅ `_boot` 先写 lease；`window_archive_hour` |
| P1-3 时钟三级 | ✅ `TimeSync.skew_tier()` / 单调推算 |
| P1-4 manual token / 同源 / 限流 | ✅ |
| P1-5 置信度 / 同词抑制 / 复核队列 | ✅ API + `/news` 复核卡片 |
| P1-6 CSV timezone | ✅ 缺列整批拒绝 |
| P1-7 enforce_risk=false = ALERT ONLY | ✅ 顶栏 + 需输入 `CONFIRM NO-GUARD` |
| P1-8 回测窗过滤 + 对比报告 | ✅ 见下「回测对比实现说明」 |
| P1-9 / P2-5 指标 | ✅ `/api/metrics/news-intel` |
| P2-1 reduce 默认 0.3 + 二次确认 | ✅ |
| P2-3 nonce 落库 + 常量时间比较 | ✅ `ni_nonce` |

### 回测对比实现说明（§8）

- 入口：`POST /api/strategies/{id}/backtest`，参数 `news_window_filter=off|exclude|only`、`news_compare=true`（三模式并列）、`news_windows=[{start_at,end_at}]`（缺省读库：`ni_window_state` + 未物化的日历事件，按 A 级前 30 / 后 60 分钟推算）。
- 引擎在**回放时**门控新开仓（不是事后过滤，权益曲线与回撤随之变化）；平仓/止损/止盈不受窗限制，与实盘 `evaluate_close` 一致。
- 报告并列 off / exclude / only：收益、最大回撤、交易数、胜率、PF、**窗内样本占比**、被拦信号数；分「全样本」「测试集」两段，主结论取全样本。
- 判定：`exclude` 相对 `off` 风险调整后收益不劣于基线 **且** 最大回撤改善 → `PASS`；否则 `FAIL` → 建议 `position_action=none`；窗内无样本 → `INCONCLUSIVE`。风险调整分：盈利时 收益%/最大回撤，亏损时直接比收益%（避免回撤越小亏损越“差”的反直觉）。
- 样本门槛：基线 < 30 笔或窗内 < 10 笔时 `confidence=LOW`，结论仅供参考。
- 落库：`strategy_metrics` 写三行（`BACKTEST` 基线含完整对比 `meta_json.news_compare`、`BT_NEWS_EXCL`、`BT_NEWS_ONLY`）。
- 前端：StrategyManager「事件窗对比」按钮 → 三模式并列表 + 结论。
- 可复现：同输入 K 线与窗口，结果逐字节一致（引擎无随机性，已验证）。

### 附 E.1 第一档补充（2026-12-06）

- **UNKNOWN 本地接管（§5.4）**：`local_stop_takeover` 为该 symbol 上已有仓位补本地硬止损（已有硬止损不覆盖；无止损价时用 entry ∓ 1.0×ATR，无 ATR 则 P0 且不编造止损）；注册表 2 小时内每 tick 复查，覆盖延迟成交。仅本地，交易所保护单未确认时发 `UNPROTECTED_ORDERS`。
- **watchdog 重启 Runtime（§5.7 / §2.3）**：交易 watchdog 每 15s 调用 `watchdog_check`；任务退出或 60s 无完成 tick → 后台重启（先 `_boot` 写 lease，再起循环）；重启后仍未恢复满 10 分钟 → P0 `news_intel.runtime_manual`，直到一次 tick 成功才清除。启动期间（`_booting`）不判定为挂掉。
- **release 后 30 秒不重进（§6.1）**：`_enter` / `_enter_cooldown` 在 30 秒内拒绝同窗激活。注：`CLOSED` 行本就不被 tick 查询，此守卫是对未来激活路径的显式保证，守卫状态为进程内存（重启后 CLOSED 行不被加载）。
- **reduce_stuck P0（§9.1）**：`news_intel.reduce_stuck`，与指标同一入口。
- **测试**：`tests/unit/test_tier1_safety.py` 共 10 例；对 5 处关键逻辑做变异（删守卫、关 stall、删 reduce 告警、接管覆盖已有止损、删 10 分钟升级），全部被抓住。
- **冒烟发现并修复**：启动时 watchdog 在 `_boot` 期间误判 `task_dead`、发出一次误报重启；已加 `_booting` 保护，并补回归用例。