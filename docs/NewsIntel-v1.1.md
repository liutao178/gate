# 产品与技术需求文档（PRD）：消息面情报与事件风控模块（NewsIntel）

**版本：v1.1.1（在 v1.1.0 上补：作用域、Fail-Safe 矩阵、开仓单判定、时钟契约、FOMC 双锚点、M1 收口与默认决策拍板）**  
**修订日期：2026-12-06**  
**文件名：`NewsIntel-v1.1.md`（内容版本 v1.1.1）**  
**来源素材：`xw.md`**  
**宿主系统：`Gate-v1.0.6` 智能体量化交易系统（Gate 直连 · 单通道编排）**

---

## 版本变更摘要

### v1.1.0 → v1.1.1（本稿）

1. **事件作用域 `scope`**：宏观事件默认 `ALL`（白名单全部合约）；币种事件 `SYMBOL` / `SYMBOL_SET`。
2. **Fail-Safe 矩阵**：统一重启失败 / `data_trust` / lease 过期 / `enforce_risk` 的松紧行为。
3. **开仓单 vs 保护单判定**：对齐宿主 `reduceOnly` / `auto_size=close_*` / `position_stops`。
4. **时钟**：窗口边界一律用 `TimeSync` 校准时间；时钟异常跟宿主停开仓。
5. **FOMC**：父事件 + `decision_at` / `press_at` 双锚点建窗。
6. **等级默认姿态写死**；补全 `COOLDOWN`；`tighten`/`reduce` 执行细节。
7. **Ready / Metrics** 挂载；表最小字段；M1 收口；§12 开放问题全部拍板。
8. **修正**：`GOLD_FLOW` 标 Deferred；NI-CFM-06 优先级笔误；波动率解除改 M2；lease 改为心跳续约 + 过期保持最后快照（不静默放行）。

### v1.0.0 → v1.1.0（仍有效）

进窗处置、窗口持久化、data_trust、行为级验收、Webhook 安全、否定词规则等。

---

## 0. 文档目的与边界

### 0.1 要解决什么问题

宿主系统当前能力：**行情 → 指标/策略 → AI 研判 → 硬风控 → Gate 下单**。  
缺口：**宏观与币圈消息面**没有结构化接入，策略无法在高冲击事件前后自动降仓、禁开仓或收紧止损。

本模块补齐：

1. **可日历化事件**的提前量（FOMC / 非农 / CPI / PCE 等）。
2. **突发消息**的分类入库与告警（监管、被盗、脱锚、技术黑天鹅等）。
3. **资金真伪确认数据**（ETF 净流、爆仓额、FedWatch 概率跳变）。
4. 与 `RiskGuard` / `TradingOrchestrator` / `Notifier` 的**确定性联动**（不靠 LLM 读标题下单）。

### 0.2 非目标（本版不做）

- 不做口播脚本、内容运营后台。
- 不接入 Bloomberg / Reuters 付费终端（预留接口）。
- **不承诺「抢第一秒成交」**；本版目标是**提前布局 + 事件窗风控**。
- 不替代 `StrategyEngine`；消息面只提供**环境态与约束**，不生成开仓方向。
- **不做存量仓收益优化**；只做防守（禁开、减仓、收紧止损）。
- **首版不做外盘/黄金通道**（`GOLD_FLOW` 分类保留为 Deferred，不进 M1 验收）。
- **首版不做策略级 opt-out**（全部策略服从全局 News 约束；P2 再议）。

### 0.3 设计原则

| 原则 | 说明 |
| --- | --- |
| 日历优先于快讯 | 已知发布时间的事件必须能提前 N 分钟进窗；快讯只做事后冷静期 |
| 确定性执行 | 降仓/禁开仓/撤单由代码执行，禁止仅依赖模型解读标题 |
| **失败要保守** | 不确定时按「更危险」处理并告警；具体松紧以 **§3.5.1 Fail-Safe 矩阵** 为准 |
| 多源可降级 | 单源失败不影响已调度窗口；降级必须显式可见 |
| 可审计 | 每条事件、每次风控动作写入 SQLite，可回放 |
| 本机单用户 | `127.0.0.1`、免登录、Windows 首选 |

### 0.4 已拍板的产品决策（原 §12）

| # | 决策 |
| --- | --- |
| D1 | 首版标的：**仅 Gate 合约白名单**（典型 BTC/ETH 永续）；黄金/外盘 Deferred |
| D2 | 进窗默认 `position_action=none`（只告警+禁开+撤开仓单；不自动减仓/收紧） |
| D3 | COOLDOWN 分档：**A=30min，B=15min，C 不进窗** |
| D4 | M1：日历允许 CSV/ICS 手动导入；**FedWatch 或 ETF 净流至少 1 个自动源** |
| D5 | `fail_closed` 默认 `false`（无日历数据时不因「未知」永久锁死交易），但必须 P0 红标告警；**已调度窗口与恢复失败仍偏严**（见矩阵） |

---

## 1. 产品概述

### 1.1 一句话定位

为 Gate 交易运行时提供 **「宏观/币圈事件日历 + 多源情报入库 + 事件窗硬风控」**，使账户在高冲击消息前后默认偏防守。

### 1.2 用户价值

| 角色 | 价值 |
| --- | --- |
| 手动盯盘用户 | 一眼看到本周 A 级事件、倒计时、建议仓位姿态 |
| 自动策略用户 | 事件窗内自动禁开仓/撤挂单/降杠杆/收紧敞口，减少数据公布瞬间被扫 |
| 审计/复盘 | 暴涨暴跌时段可关联到入库事件与风控动作 |

### 1.3 成功标准（行为级）

1. **窗口内、scope 覆盖合约上**：新开仓拦截率 **100%**；已挂**开仓单**成交数 **0**（保护单除外）。
2. 进窗到「scope 内开仓单撤完」**< 2s**；事件入库到告警 **< 5s**。
3. 进程重启后窗口状态恢复正确率 **100%**；无法判定时默认视为在窗内（人工可解除）。
4. 数据源故障**不得静默失效**：`STALE` / `UNAVAILABLE` + 告警。
5. 事件时间被源修订后，**60s 内**窗口重算生效。
6. Dry-Run 全链路可演示；实盘联动经全局开关，服从 Kill Switch。

---

## 2. 业务对象与分类体系

### 2.1 事件大类（EventCategory）

| code | 名称 | 可日历化 | 默认杀伤力 | 默认 scope | 首版 |
| --- | --- | --- | --- | --- | --- |
| `FED` | 美联储（FOMC/点阵图/主席发布会/官员讲话） | 部分 | A | `ALL` | ✅ |
| `MACRO_DATA` | 通胀与就业（非农/CPI/核心CPI/PCE/ADP） | 是 | A | `ALL` | ✅ |
| `GEO_ENERGY` | 地缘与能源 | 否 | A/B | `ALL` | ✅（关键词/手动） |
| `GOLD_FLOW` | 央行买金 / 黄金 ETF | 慢变量 | B | — | ⏸ Deferred |
| `CRYPTO_NATIVE` | 币圈专属雷与资金流 | 部分 | A | `SYMBOL` 或 `SYMBOL_SET` | ✅ |
| `TECH_SWAN` | 技术性黑天鹅 | 否 | A | `ALL` | ✅ |

### 2.1.1 作用域（Scope）— v1.1.1 必实现

| scope | 含义 | 进窗动作作用对象 |
| --- | --- | --- |
| `ALL` | 当前风控白名单内**全部**合约 | 逐 symbol 撤开仓单 / 禁开仓 / 可选减仓 |
| `SYMBOL` | 单一合约 | 仅该 symbol |
| `SYMBOL_SET` | 合约列表（如 `BTC_USDT,ETH_USDT`） | 列表内全部 |

**规则**

- 宏观日历事件（`FED` / `MACRO_DATA`）创建时若未指定 scope → **强制 `ALL`**。
- 手动创建事件：**必须**选择 scope；选 `SYMBOL*` 时必须填合约。
- 快讯命中某币关键词 → 默认 `SYMBOL` 或模板配置的 `SYMBOL_SET`；无法识别币种 → `ALL`。
- 验收「窗内挂单成交数 = 0」的统计范围 = **该窗口 scope 并集**，不是单个偶然 symbol。

### 2.2 A 级爆点清单（必须内置模板）

1. **FOMC 利率决议 + SEP/点阵图 + 主席发布会**（见 §2.2.1）
2. **非农 NFP**：每月第一个周五；看新增就业、失业率、平均时薪。
3. **CPI / 核心 CPI**。
4. **核心 PCE**。
5. **美联储主席讲话 / Jackson Hole / 官员鹰鸽转向**（半日历）。
6. **地缘升级模板**（手动或快讯命中关键词）。
7. **美债拍卖异常 / 政府停摆 / 债务上限**。
8. **币圈专属**：ETF 净流异常、24h 爆仓额阈值、交易所被盗/破产、稳定币脱锚、SEC 起诉、巨鲸/休眠地址、减半、硬分叉、量子/AI 安全、上币下架。

模板时间必须标记 `reference_only=true` 且带 `source_url`；**ICS/CSV 导入的实际排期覆盖模板参考时间**（时间锚点冲突优先级同 severity：人工 > 导入源 > 模板）。

#### 2.2.1 FOMC 双锚点建窗（v1.1.1）

```text
父事件: FOMC_DAY (category=FED, severity=A, scope=ALL)
  anchors:
    decision_at  # 利率决议公布
    press_at     # 主席发布会开始；可空
  window:
    start = decision_at - a_window_before_min
    end   = (press_at ?? decision_at) + a_window_after_min
```

- 仅有决议、无发布会：`end = decision_at + after`。
- 参考冬令时约北京 03:00 / 03:30（夏令时各提前 1h）**仅作 reference_only**，上线以数据源为准。
- 不拆成两个独立窗口再 merge（避免只排到一半时窗长错误）；UI 可展示两个锚点。

### 2.3 杀伤力、星级与默认姿态（写死）

| 等级 | 含义 | 默认风控姿态（v1.1.1） |
| --- | --- | --- |
| `A` | 顶级冲击 | `block_new_entries` + `cancel_open_orders` + 强告警；`position_action` 跟全局配置（默认 `none`） |
| `B` | 中等冲击 | **不**默认禁开仓；施加 `max_leverage` 上限（默认 ≤3）+ 告警；**不**撤挂单 |
| `C` | 关注 | 仅日历/快讯展示与可选提醒 |

**severity 冲突消解（高 → 低）：**

```
人工覆盖 > 关键词高置信规则 > 日历源星级 > 内置模板默认值
```

- 冲突写 `audit_log`：`news_intel.severity_conflict`。
- 人工覆盖有效期默认 24h，过期回落并告警。
- 关键词仅当 `confidence ≥ high` 才允许高于日历源。

### 2.4 事件窗状态机

```
SCHEDULED ──(T-pre_alert)──▶ ALERTING ──(T-window_start)──▶ IN_WINDOW
                                                              │
                    ◀──── CLOSED ◀─(T_end；M1 仅时间 / M2+ 可选波动率)──┘

突发类：INGESTED ──▶ CLASSIFIED ──▶ COOLDOWN(A=30m / B=15m) ──▶ CLOSED
```

**约束**

- 状态持久化到 `ni_window_state`，**禁止只存内存**。
- 重启重建失败 → 默认 `IN_WINDOW`（scope=`ALL`），直到人工解除。
- 比较 `now` 与窗边界：必须用 **§3.4.0 时钟契约**。

#### 2.4.1 COOLDOWN 行为补全（v1.1.1）

| 项 | COOLDOWN | IN_WINDOW（A） |
| --- | --- | --- |
| 禁开仓 | ✅ | ✅ |
| 撤开仓挂单 | ❌ | ✅（若 `cancel_open_orders`） |
| slippage_guard | ❌ | ✅ |
| 减仓 / tighten | ❌ | 仅当 `position_action≠none` |
| 与日历窗重叠 | **取并集更严**（任一要求禁开则禁开；撤单以 IN_WINDOW 为准） | — |

### 2.5 窗口合并规则（已落地）

- 两个窗口间隔 **< `merge_gap_min`（默认 15）分钟** → 合并（`min(start)`、`max(end)`、最高 severity、scope 取并集）。
- 幸存者保留 `window_id`；被吸收窗 `CLOSED`，`merged_from` 互指；告警 `window.merged`。
- `merge_gap_min <= 0` → 关闭合并。

---

## 3. 功能需求

### 3.1 经济日历（P0）

| ID | 需求 | 优先级 |
| --- | --- | --- |
| NI-CAL-01 | 同步未来 ≥14 天、历史 ≥7 天 | P0 |
| NI-CAL-02 | 字段含：名称、国家、预测/前值/公布值、星级、原始时区、北京时间、来源、`source_url`、`scope`、锚点 | P0 |
| NI-CAL-03 | 夏令时/冬令时按源时区换算 | P0 |
| NI-CAL-04 | 每周日「下周 A/B 级摘要」 | P0 |
| NI-CAL-05 | 提前推送 30/15/5 分钟（可多选） | P0 |
| NI-CAL-06 | 手动添加/屏蔽 | P1 |
| NI-CAL-07 | 事件时间变更 → 60s 内重算窗口 + 告警 | P0 |

### 3.2 快讯与突发入库（P1）

| ID | 需求 | 优先级 |
| --- | --- | --- |
| NI-NEWS-01 | 统一模型含 `confidence`、`scope` | P0 |
| NI-NEWS-02 | 关键词引擎支持否定词与极性 | P0 |
| NI-NEWS-03 | 去重：标题指纹 + 同源 id + 时间窗近似 | P0 |
| NI-NEWS-04 | 适配器可插拔；单源失败仅降级该源 | P0 |
| NI-NEWS-05 | 高 severity → `COOLDOWN`（事后冷静期） | P1 |
| NI-NEWS-06 | AI `risk_bias` 可选；超时丢弃；**不得进风控链** | P2 |

否定/极性示例：

| 命中词 | 上下文 | 结果 |
| --- | --- | --- |
| 被盗 | 「否认被盗」/「未发生被盗」 | 降为 C，不进 COOLDOWN |
| SEC | 「批准 ETF」 | 中性 |
| SEC | 「驳回 / 起诉 / 罚款」 | 升为 A |

### 3.3 确认数据（资金真伪）

| ID | 需求 | 数据 | 优先级 |
| --- | --- | --- | --- |
| NI-CFM-01 | BTC 现货 ETF 每日净流 | SoSoValue / Farside | P0 |
| NI-CFM-02 | 净流/连续流出超阈值 → 告警 | 配置项 | P0 |
| NI-CFM-03 | 24h 爆仓额 / 多空比 | CoinGlass 等 | P1 |
| NI-CFM-04 | FedWatch 概率 | 公开适配器 | P0 |
| NI-CFM-05 | 跳变 ≥ 阈值且**连续 2 次确认** → 告警 | — | P0 |
| NI-CFM-06 | 黄金 ETF / DXY | — | P2 Deferred |

- 确认数据必须带 `as_of`、`is_eod`。
- **ETF 净流 T+1，禁止用于盘中硬风控**；UI 必须显示 `as_of` / `EOD`。

### 3.4 事件窗硬风控（P0）

**严禁**仅弹窗而策略仍开仓。**必须**写入 `RiskGuard` 可消费约束。

| ID | 需求 | 优先级 |
| --- | --- | --- |
| NI-RSK-01 | `news_intel.enabled` / `enforce_risk` | P0 |
| NI-RSK-02 | IN_WINDOW 且 ≥A：`block_new_entries=true`（作用于 scope） | P0 |
| NI-RSK-03 | 窗内 `max_leverage` / `max_notional` 收紧（B 级主要靠杠杆上限） | P0 |
| NI-RSK-04 | 进窗处置见 §3.4.1 | P0 |
| NI-RSK-05 | slippage_guard 对称：公布前 60s + 后 120s 禁**市价开仓**；平仓/止损不受限 | P0 |
| NI-RSK-06 | 与 Kill Switch / 对账失败 / AI 熔断 / 时钟异常取更严 | P0 |
| NI-RSK-07 | 拦截写审计 + **约束快照** | P0 |
| NI-RSK-08 | 波动率回落延长解除 | **P1 / M2** |
| NI-RSK-09 | 开仓单/保护单判定（§3.4.1.1） | P0 |
| NI-RSK-10 | Ready / Metrics 暴露 news 状态 | P0 |

#### 3.4.0 时钟契约（v1.1.1）

- 所有 `window_start` / `window_end` / `slippage_guard` / lease 比较使用宿主 **`TimeSync.now()`**（交易所服务器时间校准），禁止裸用本地墙钟。
- `|local - exchange|` 超过宿主时钟阈值 → 记 `news_intel.clock_skew`，**停开仓**（与宿主一致），已有 IN_WINDOW 约束保持。
- 日历事件存储：UTC 或带明确 offset 的 timestamptz；展示转北京时间。

#### 3.4.1 进窗处置流程

```
onEnterWindow(window):
  symbols = resolve_scope(window.scope)   # ALL → 当前白名单
  1. 冻结     对 symbols 置 block_new_entries（先于任何网络 IO）
  2. 撤单     对每个 symbol：撤销「开仓单」（§3.4.1.1）；保护单不撤
              在 TradingOrchestrator 的 per-symbol 锁内执行
              失败重试 3×（500ms）→ P0 `UNPROTECTED_ORDERS`
  3. 存量仓   position_action（默认 none）
              none    : 仅告警
              reduce  : 见 §3.4.1.2
              tighten : 见 §3.4.1.2
  4. 快照     写入 SharedBus + ni_constraint_snapshots；启动 lease 心跳
  5. 审计     news_intel.window_enter
```

幂等：按 `client_order_id` / `position_stop.version` / `window_id+action+symbol` 去重；重启可重放。

##### 3.4.1.1 开仓单 vs 保护单（对齐 Gate）

**保护单（不撤）** — 满足任一：

1. `reduceOnly == true`
2. 条件单 / 计划委托带 `auto_size in {close_long, close_short}`
3. 订单 id / `client_order_id` 已登记在宿主 `position_stops` / `hard_stops`

**开仓单（要撤）**：未成交的限价/条件单，且**不是**保护单。

**不确定**（字段缺失、无法归类）：**不撤**，记 `news_intel.order_class_unknown` P1 告警（避免误撤止损）。  
（与「窗内开仓挂单成交数 = 0」验收：未知单需人工/复核；自动化验收用例只用可明确分类的单。）

Dry-Run：记意图与审计，**不调用**真实撤单/减仓接口。

##### 3.4.1.2 reduce / tighten 细节

**reduce**

- 仅 `reduceOnly` 市价（或宿主规定的只减仓路径）；走意图日志。
- `reduce_ratio`∈(0,1]；按当前仓位数量计算，向下取整到合约 lot。
- 滑点：复用宿主市价减仓保护；失败 → 告警，不重试开仓方向单。
- 必须持有该 symbol 编排锁。

**tighten**（已落地）

- ATR：优先 **5m K 线、周期 14**（不足回退 15m）；取最近**已收盘** ATR。
- 多头：`candidate = 入场价 - 1.0×ATR`；`new = max(当前止损, candidate)`，再夹到 `mark×(1-min_stop_distance)` 以下（**只抬高止损**）。
- 空头：`candidate = 入场价 + 1.0×ATR`；`new = min(当前止损, candidate)`，再夹到 `mark×(1+min_stop_distance)` 以上（**只压低止损**）。
- 无足够 K 线 / ATR 无效 / 无法更紧 → **跳过**，告警 `news_intel.tighten_skipped`，不阻断禁开/撤单。
- 更新：`stop_version++`、旧 `position_stops`→`REPLACED`、撤旧条件单（Live）、`place_price_order` 重挂、同步 `hard_stops`。

#### 3.4.2 检查顺序（插入宿主风控链）

1. Kill Switch  
2. 对账 / Ready（含时钟）  
3. **NewsIntel**（IN_WINDOW / COOLDOWN / slippage_guard / fail-safe）  
4. 白名单 / 冷却 / 敞口 / 价格合法性  
5. 下单  

#### 3.4.3 窗口解除（已落地）

**默认**：`now >= window_end`（TimeSync）→ 解除。`vol_release_enabled=false`。

**可选波动率条件**：时间到 **且** `ATR < vol_release_multiple × 进窗 baseline ATR`（scope 主力 symbol）。不满足则 `end_at += window_extend_min`，`extensions++`，告警 `window.extended`；达到 `window_max_extensions` 后强制关闭。baseline 写入进窗快照 `baseline_atr`，重启可恢复。

解除：`window.exit` 审计 → 清 lease/baseline；人工 `release` 必填 reason。

### 3.5 数据可信度与降级

| 状态 | 判定 | 风控行为 |
| --- | --- | --- |
| `OK` | 日历最近同步 < 2×poll 且窗口完整 | 正常 |
| `STALE` | 超时但 < `stale_after_hours` | **保持最近已知窗口约束（不放宽）** + P1 告警 |
| `UNAVAILABLE` | > stale 阈值，或启动无任何日历 | 见 Fail-Safe 矩阵；P0 告警 + UI 红标 |

**硬规则：不得把「没有数据」解释成「没有事件」。**

#### 3.5.1 Fail-Safe 矩阵（v1.1.1 权威）

| 场景 | `enforce_risk=true` | `enforce_risk=false` |
| --- | --- | --- |
| 正常 IN_WINDOW / COOLDOWN | 按快照执行 | 仅告警，不拦截 |
| `STALE` 且存在未结束窗口 | 继续执行该窗口约束 | 仅告警 |
| `UNAVAILABLE` 且**无**活动窗口 | `fail_closed=false`（默认）：**不**因可信度禁开，但 Ready 红灯 + P0；`fail_closed=true`：禁开仓 | 仅红灯告警 |
| 重启恢复成功且仍在窗内 | 幂等重放进窗处置 | 恢复展示，不处置资金 |
| 重启恢复**失败** / 时间不明 | **强制 IN_WINDOW + scope=ALL + 禁开仓**，直到人工 `release` | 仍强制禁开（安全优先；与「仅告警」例外：**恢复失败不受 enforce_risk 放行**） |
| `get_news_constraints` 内部异常 | 返回 `block_new_entries=true` | 同左（读路径失败偏严） |
| lease **心跳正常** | 约束有效 | — |
| lease **过期**（模块疑似卡死） | **保持最后快照约束不放行** + P0 `LEASE_EXPIRED`；不自动解除窗口 | 保持展示；人工处理 |
| 人工 release | 解除该窗；写 reason | 同左 |

**Lease 机制**

- `lease_ttl_sec` 默认 120s；`EventWindowManager` 每 `lease_heartbeat_sec`（默认 30s）续约。
- RiskGuard **不**因过期而清空约束（修正 v1.1.0「过期即失效」）；过期 = 故障信号，保持防守直至人工或心跳恢复。

### 3.6 告警与通知（P0）

| ID | 需求 | 优先级 |
| --- | --- | --- |
| NI-NTF-01 | 复用 `Notifier` | P0 |
| NI-NTF-02 | 含 `window.enter/exit/extended`、`source.down`、`trust.degraded`、`lease.expired`、`clock_skew`、`order_class_unknown` | P0 |
| NI-NTF-03 | 去抖 5 分钟；FedWatch 二次确认 | P0 |
| NI-NTF-04 | 每日 08:00 情报日报 | P1 |

### 3.7 前端（P0）

导航：**消息情报**（`/news`）。

| 区块 | 内容 |
| --- | --- |
| 本周日历 | 时间轴；A 级高亮；倒计时；scope；合并窗 Tag（M2） |
| 快讯流 | 分类 / severity；人工复核队列（M2） |
| 确认面板 | ETF（`as_of`/`EOD`）、FedWatch、爆仓 |
| 风控姿态 | phase、快照、`data_trust`、lease、拦截数 |
| 设置 | 源、阈值、`position_action`、`fail_closed`、`vol_release_enabled`、手动解除（填原因） |

顶栏：`News: IDLE | ALERT | IN_WINDOW | COOLDOWN | STALE`（`UNAVAILABLE` 用红 Tag）。

---

## 4. 数据源分层与适配器

### 4.1 分层

| 层级 | 定位 | 本版 |
| --- | --- | --- |
| L0 | BLS / BEA / Fed | P1 深链 |
| L1 | FedWatch | P0 |
| L2 | 中文聚合日历 | CSV/ICS / 开放 API；注意 TOS |
| L3 | 英文快讯 | P2 |
| L4 | ETF / 爆仓 / 巨鲸 | P0–P1 |
| L5 | Bloomberg 等 | 预留 |

### 4.2 适配器接口

```text
NewsSourceAdapter
  - name: str
  - mode: auto | manual
  - fetch_calendar(start, end) -> list[CalendarEvent]
  - fetch_news(since) -> list[NewsItem]
  - fetch_confirm_metrics() -> list[ConfirmMetric]
  - health() -> SourceHealth{ state, last_ok_at, consecutive_failures }
```

超时 8s、重试 ≤2、熔断 15min；原文落 `ni_raw_payload`；**不得下单或改风控**。  
`mode=manual` 不计入「自动源」验收。

### 4.3 MVP 最小源

1. 日历：CSV/ICS + 内置模板（`source_url`）  
2. FedWatch **或** ETF 净流 ≥1 个 `auto` 源  
3. 快讯：Webhook / 手动粘贴（M2 完善）

### 4.4 权威性与时效

| 数据 | 频率 | 主动硬风控 | 备注 |
| --- | --- | --- | --- |
| 经济日历 | 日/周 | ✅ | 唯一事前依据 |
| 快讯 | 轮询 | ❌ 仅 COOLDOWN | 滞后 |
| FedWatch | 15min | ❌ 仅告警 | 需去抖 |
| ETF 净流 | T+1 | ❌ | 环境判断 |
| 爆仓额 | 小时/日 | ❌ 仅告警 | 滞后 |

---

## 5. 与宿主架构的集成

### 5.1 模块位置

```
NewsIntelRuntime
  ├── CalendarSyncJob
  ├── NewsIngestJob
  ├── ConfirmMetricsJob
  ├── EventWindowManager  ──▶ SharedBus.news_state + lease 心跳
  ├── WindowRecovery
  └── RiskBridge          ──▶ RiskGuard（纯内存，<5ms）
```

```text
backend/app/core/news_intel/
  __init__.py
  taxonomy.py
  calendar_sync.py
  news_ingest.py
  confirm_metrics.py
  event_window.py
  window_recovery.py
  risk_bridge.py
  order_classify.py          # 开仓单/保护单
  adapters/...
backend/app/api/news_intel.py
frontend/src/pages/NewsIntel.tsx
```

### 5.2 SharedBus 状态

```json
{
  "news_intel": {
    "enabled": true,
    "phase": "IN_WINDOW",
    "data_trust": "OK",
    "window_id": "w_20261211_fomc",
    "scope": "ALL",
    "symbols": ["BTC_USDT", "ETH_USDT"],
    "active_events": [
      {
        "id": "evt_1",
        "title": "FOMC_DAY",
        "category": "FED",
        "severity": "A",
        "decision_at": "...",
        "press_at": "...",
        "window_start": "...",
        "window_end": "..."
      }
    ],
    "constraints": {
      "block_new_entries": true,
      "max_leverage": 3,
      "slippage_guard": true,
      "cancel_open_orders": true,
      "position_action": "none"
    },
    "lease_expires_at": "...",
    "updated_at": "..."
  }
}
```

### 5.3 API

| Method | Path | 说明 |
| --- | --- | --- |
| GET | `/api/news/calendar` | 日历 |
| GET | `/api/news/week-summary` | 周摘要 |
| GET | `/api/news/feed` | 快讯 |
| GET | `/api/news/confirm` | 确认数据 |
| GET | `/api/news/state` | phase / constraints / trust / lease |
| GET | `/api/news/windows/active` | 活动窗 + 快照 |
| GET | `/api/news/trust` | 可信度与源健康 |
| POST | `/api/news/windows/{id}/release` | 人工解除（**必填 reason**，二次确认） |
| PUT | `/api/news/settings` | 配置 |
| POST | `/api/news/events` | 手动创建（必填 scope） |
| POST | `/api/news/webhook/ingest` | HMAC 推入 |
| POST | `/api/news/calendar/import` | CSV/ICS |

Webhook 密钥存 `ni_settings` / 宿主 settings，不明文回显。

### 5.4 Ready / Metrics（v1.1.1）

**Ready**（并入宿主 `/api/.../ready` 或 overview）增加：

```json
"news_intel": {
  "enabled": true,
  "phase": "IDLE",
  "data_trust": "OK",
  "lease_ok": true,
  "enforce_risk": true
}
```

**Metrics**：`/api/metrics/news-intel`（或并入现有 metrics）

- `blocks_total` / `cancels_total` / `cancel_latency_ms`  
- `windows_active` / `window_duration_sec`  
- `source_failures` / `lease_expired_total` / `recovery_fail_total`

### 5.5 数据表最小字段

**`ni_calendar_events`**：`id, external_id, source, title, country, category, severity, scope, symbols_json, decision_at, press_at, scheduled_at, timezone, forecast, previous, actual, source_url, reference_only, disabled, raw_json, updated_at`

**`ni_window_state`**：`window_id, state, scope, symbols_json, severity, start_at, end_at, entered_at, exited_at, extensions, merged_from_json, version, updated_at`

**`ni_constraint_snapshots`**：`id, window_id, rules_json, lease_expires_at, created_at`

**`ni_news_items`**：`id, source, title, body, url, published_at, category, tags_json, severity, confidence, scope, symbols_json, raw_json, created_at`

**`ni_confirm_metrics`**：`id, metric_key, value_json, as_of, is_eod, source, created_at`

**`ni_source_health`**：`source, state, last_ok_at, consecutive_failures, updated_at`

**`ni_event_outcomes`**：`event_id, symbol, ret_30m, range_30m, direction, created_at`（M3）

**`ni_settings`**：键值或 JSON blob（含 webhook secret 哈希）

**`ni_raw_payload`**：`id, source, fetched_at, payload_blob`

### 5.6 RiskGuard 接口契约

```python
def get_news_constraints(symbol: str, now: datetime) -> NewsConstraints:
    """不抛异常；异常 → block_new_entries=True。
    纯内存；无网络；<5ms。
    lease 过期：保持最后快照 + 调用方可见 lease_expired=True。
    """

@dataclass
class NewsConstraints:
    block_new_entries: bool
    cancel_open_orders: bool
    max_leverage: float | None
    max_notional_multiple: float | None
    slippage_guard: bool
    window_id: str | None
    scope_symbols: list[str] | None  # None=不适用；空列表不应出现
    lease_expires_at: datetime | None
    lease_expired: bool
    data_trust: str
```

---

## 6. 配置项与默认值

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `news_intel.enabled` | `true` | 总开关 |
| `news_intel.enforce_risk` | `true` | 强制约束（恢复失败例外见矩阵） |
| `news_intel.pre_alerts_min` | `[30,15,5]` | 提前提醒 |
| `news_intel.a_window_before_min` | `30` | A 级窗前 |
| `news_intel.a_window_after_min` | `60` | A 级窗后 |
| `news_intel.b_max_leverage` | `3` | B 级杠杆上限 |
| `news_intel.slippage_guard_before_sec` | `60` | 公布前 |
| `news_intel.slippage_guard_after_sec` | `120` | 公布后 |
| `news_intel.block_entries_min_severity` | `A` | 禁开最低等级 |
| `news_intel.position_action` | `none` | `none\|reduce\|tighten` |
| `news_intel.reduce_ratio` | `0` | 减仓比例 |
| `news_intel.cancel_open_orders` | `true` | 进窗撤开仓单 |
| `news_intel.vol_release_enabled` | `false` | M1 关闭；M2 可开 |
| `news_intel.window_extend_min` | `15` | 延长步长 |
| `news_intel.window_max_extensions` | `3` | 最多延长 |
| `news_intel.vol_release_multiple` | `1.5` | ATR 回落倍数 |
| `news_intel.fail_closed` | `false` | UNAVAILABLE 且无活动窗时是否禁开 |
| `news_intel.cooldown_min_a` | `30` | A 冷静期 |
| `news_intel.cooldown_min_b` | `15` | B 冷静期 |
| `news_intel.merge_gap_min` | `15` | 合并间隔（M2） |
| `news_intel.lease_ttl_sec` | `120` | lease 过期 |
| `news_intel.lease_heartbeat_sec` | `30` | 续约周期 |
| `news_intel.etf_outflow_alert_usd` | `5e8` | ETF 告警 |
| `news_intel.fedwatch_jump_pct` | `10` | 概率跳变 |
| `news_intel.stale_after_hours` | `6` | UNAVAILABLE |
| `news_intel.calendar_poll_min` | `60` | 日历轮询 |
| `news_intel.news_poll_sec` | `30` | 快讯轮询 |
| `news_intel.confirm_poll_min` | `15` | 确认轮询 |
| `news_intel.webhook_max_bytes` | `65536` | body 上限 |
| `news_intel.webhook_rate_per_min` | `60` | 限流 |
| `news_intel.atr_timeframe` | `5m` | tighten / vol |
| `news_intel.atr_period` | `14` | ATR 周期 |

---

## 7. 风控与合规

1. 消息面**从不直接开仓**；`risk_bias` 仅展示。  
2. 止损 / 减仓 / Kill Switch > 情报结论。  
3. 默认导入/Webhook，避免违规爬取。  
4. UI 定位为**风险事件管理**，不承诺收益。  
5. 自动减仓必须 `reduceOnly` + 意图日志 + 保护单流程。  
6. Webhook：HMAC-SHA256 + 时间戳 ±5min + nonce；body≤64KB；≤50 条/次；60/min；入库转义；前端禁止 `dangerouslySetInnerHTML`。  
7. 人工 `release` 必填 `reason`。

---

## 8. 里程碑（收口后）

### M1 — MVP

- 日历 CSV/ICS + 内置模板（`source_url`、FOMC 双锚点）
- Scope：`ALL` / `SYMBOL` / `SYMBOL_SET`
- EventWindowManager + 进窗冻结/撤开仓单/快照 + **lease 心跳**
- 窗口持久化 + 重启重建 + Fail-Safe 矩阵
- RiskGuard 接入 + TimeSync 时钟
- `data_trust` + Ready/Metrics 字段
- Dashboard Tag + `/news` 基础页 + 预提醒
- FedWatch **或** ETF **≥1 自动源**
- **M1 窗口解除 = 时间到**（`vol_release_enabled=false`）
- Dry-Run 演示进窗链路

### M2

- 快讯 Webhook（HMAC）+ 否定词 + 人工复核
- ETF + FedWatch 双确认
- 周摘要、源健康、日报
- 窗口合并、`vol_release` 延长
- 回测事件窗标记（排除/包含对比）

### M3

- 爆仓/巨鲸等
- 可选 AI 摘要
- 更多自动日历源
- `ni_event_outcomes` 复盘看板
- 策略级 opt-out（若仍需要）

---

## 9. 测试要点

| # | 用例 | 期望 | 里程碑 |
| --- | --- | --- | --- |
| 1 | 导入 FOMC（双锚点） | 北京时间与窗 = decision−30m → press+60m | M1 |
| 2 | `enforce_risk` + IN_WINDOW + scope=ALL | 白名单内开仓全拦截并审计 | M1 |
| 3 | 窗前 BTC/ETH 各挂限价开仓单 | 2s 内均撤；保护单仍在 | M1 |
| 4 | 无法归类订单 | 不撤 + `order_class_unknown` | M1 |
| 5 | `enforce_risk=false` | 正常窗仅告警；**恢复失败仍禁开** | M1 |
| 6 | 公布前后 slippage 市价开仓 | 拒；平仓/止损可 | M1 |
| 7 | 日历 STALE | 保持已知窗 + P1 | M1 |
| 8 | UNAVAILABLE 无活动窗 | 红标；默认仍可开仓 | M1 |
| 9 | 崩溃重启仍在窗内 | 恢复 + 幂等不双撤 | M1 |
| 10 | 恢复失败 | IN_WINDOW ALL 至人工 release(reason) | M1 |
| 11 | 事件时间修订 | 60s 内重算 | M1 |
| 12 | lease 停心跳至过期 | 约束保持 + `LEASE_EXPIRED` | M1 |
| 13 | TimeSync 偏移过大 | 停开仓 + `clock_skew` | M1 |
| 14 | 「否认被盗」 | 不进 COOLDOWN | M2 |
| 15 | 两窗间隔 10m | 合并；scope 并集 | M2 |
| 16 | vol 未回落 | 延长最多 3 次 | M2 |
| 17 | ETF 超阈值 | 告警 + `as_of`；不开空 | M1 |
| 18 | Kill Switch | 更严叠加 | M1 |

---

## 10. 验收清单（行为指标）

| 指标 | 目标 | 采集 |
| --- | --- | --- |
| scope 内新开仓拦截率 | 100% | 审计 |
| scope 内开仓挂单窗内成交 | 0 | 成交 ∩ 窗 |
| 进窗→撤单完成 | <2s | 时间戳 |
| 入库→告警 | <5s | Notifier |
| 重启状态正确率 | 100% | 20 次重启 |
| 时间变更生效 | <60s | 集成测 |
| 源故障静默次数 | 0 | 故障注入 |
| lease 过期后静默放行 | 0 | 必须保持约束或人工解除 |
| Ready 含 news_intel | 通过 | 接口 |
| 与宿主职责无冲突 | 通过评审 | AI 不做硬风控 |

---

## 11. 从 `xw.md` 到需求的映射

| 原稿 | 落点 |
| --- | --- |
| 六类新闻 | §2.1（`GOLD_FLOW` Deferred） |
| A 级爆点 | §2.2 / FOMC §2.2.1 |
| 渠道分层 | §4 |
| 提前 30 分钟 | NI-CAL-05 |
| FedWatch | NI-CFM-04/05 |
| ETF/爆仓 | NI-CFM-01–03 |
| 别挂市价单 | NI-RSK-05 |
| 防守优先 | 全文；Fail-Safe §3.5.1 |

---

## 12. 开放问题

**已全部拍板，见 §0.4。** 本版无未决产品问题；实现阶段若撞宿主 API 限制，记工程 ADR，不回摆产品默认值。

---

## 附录 A：进窗处置伪代码

```python
async def on_enter_window(window: Window) -> None:
    now = time_sync.now()
    symbols = resolve_scope(window.scope, risk_whitelist)
    bus.news_state.block_new_entries = True
    bus.news_state.symbols = symbols
    await audit("news_intel.window_enter", window)

    for sym in symbols:
        async with orchestrator.lock(sym):
            orders = await gate.list_open_orders(sym)
            for o in orders:
                kind = classify_order(o)  # entry | protective | unknown
                if kind == "entry":
                    await gate.cancel_order(sym, o.id)  # dry-run: audit only
                elif kind == "unknown":
                    await notifier.p1("order_class_unknown", o)

            if cfg.position_action == "reduce" and cfg.reduce_ratio > 0:
                await orchestrator.reduce_position(sym, cfg.reduce_ratio)
            elif cfg.position_action == "tighten":
                await orchestrator.tighten_stop(sym, atr_tf="5m", period=14, mult=1.0)

    snap = build_snapshot(window, symbols)
    await store_snapshot(snap)
    start_lease_heartbeat(snap)  # every lease_heartbeat_sec refresh lease_expires_at
    bus.news_state.constraints = snap.constraints
```

## 附录 B：重启重建

```python
async def recover_on_boot() -> Phase:
    now = time_sync.now()
    try:
        rows = await db.active_windows(now)
        if any(r.start_at <= now < r.end_at for r in rows):
            for r in rows:
                await on_enter_window(r)  # idempotent
            return Phase.IN_WINDOW
        return Phase.IDLE
    except Exception:
        await notifier.p0("WINDOW_RECOVERY_FAILED")
        bus.news_state.phase = Phase.IN_WINDOW
        bus.news_state.scope = "ALL"
        bus.news_state.constraints.block_new_entries = True
        return Phase.IN_WINDOW  # 人工 release 前不放行
```

## 附录 C：Fail-Safe 速查

```text
恢复失败 / 读约束异常 / lease 过期 → 偏严（禁开或保持禁开）
UNAVAILABLE 且无活动窗 + fail_closed=false → 可交易但 P0 红标
STALE → 不放宽已有窗
enforce_risk=false → 放宽「正常窗」执行，不放宽「恢复失败」
```
