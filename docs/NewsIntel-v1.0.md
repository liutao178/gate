# 产品与技术需求文档（PRD）：消息面情报与事件风控模块（NewsIntel）

**版本：v1.0.0**  
**修订日期：2026-12-06**  
**文件名：`NewsIntel-v1.0.md`**  
**来源素材：`xw.md`（口播/情报草稿，本稿将其产品化为可开发需求）**  
**宿主系统：`Gate-v1.0.6` 智能体量化交易系统（Gate 直连 · 单通道编排）**

---

## 0. 文档目的与边界

### 0.1 要解决什么问题

宿主系统当前能力集中在：**行情 → 指标/策略 → AI 研判 → 硬风控 → Gate 下单**。  
缺口是：**宏观与币圈消息面**没有结构化接入，策略无法在高冲击事件前后自动降仓、禁开仓或提高止损优先级。

本模块补齐：

1. **可日历化事件**的提前量（FOMC / 非农 / CPI / PCE 等）。
2. **突发消息**的分类入库与告警（监管、被盗、脱锚、技术黑天鹅等）。
3. **资金真伪确认数据**（ETF 净流、爆仓额、FedWatch 概率跳变）。
4. 与 `RiskGuard` / `TradingOrchestrator` / `Notifier` 的**确定性联动**（不靠 LLM 读标题下单）。

### 0.2 非目标（本版不做）

- 不做口播脚本、内容运营后台。
- 不接入 Bloomberg Terminal / Reuters 付费终端（可预留接口）。
- 不承诺“抢第一秒成交”；本版目标是**提前布局 + 事件窗风控**，不是高频新闻套利。
- 不替代 `StrategyEngine` 的技术信号；消息面只提供**环境态与约束**，不直接生成开仓方向（方向可由后续版本可选接入 AI 归因）。

### 0.3 设计原则

| 原则 | 说明 |
| --- | --- |
| 日历优先于快讯 | 已知发布时间的事件，必须能提前 N 分钟进入“事件窗” |
| 确定性执行 | 降仓/禁开仓/点差保护由代码执行，禁止仅依赖模型解读标题 |
| 多源可降级 | 单源失败不影响日历与本地风控；快讯源可缺省 |
| 可审计 | 每条事件、每次风控动作写入 SQLite，可在流水页回放 |
| 本机单用户 | 与宿主一致：`127.0.0.1`、免登录、Windows 首选 |

---

## 1. 产品概述

### 1.1 一句话定位

为 Gate 交易运行时提供 **「宏观/币圈事件日历 + 多源情报入库 + 事件窗硬风控」**，使账户在高冲击消息前后默认偏防守。

### 1.2 用户价值

| 角色 | 价值 |
| --- | --- |
| 手动盯盘用户 | 一眼看到本周 A 级事件、倒计时、建议仓位姿态 |
| 自动策略用户 | 事件窗内自动禁开仓/降杠杆/收紧敞口，减少数据公布瞬间被扫 |
| 审计/复盘 | 暴涨暴跌时段可关联到入库事件与风控动作 |

### 1.3 成功标准（验收级）

1. 能拉取并展示未来 ≥ 14 天的经济日历（含北京时间换算）。
2. 三星及以上事件可配置「提前 30/15/5 分钟」本地告警。
3. 事件窗内新开仓默认拦截（可配置），已有仓位可配置“减仓比例”或“仅告警”。
4. 币圈侧至少接入一类确认数据：现货 BTC ETF 净流 **或** 24h 爆仓额。
5. FedWatch（或等价利率定价）概率变化超过阈值时可告警。
6. 全流程 Dry-Run 可演示；实盘联动必须经全局开关，且服从 Kill Switch。

---

## 2. 业务对象与分类体系

### 2.1 事件大类（EventCategory）

对应原素材六类新闻，产品化为枚举：

| code | 名称 | 可日历化 | 默认杀伤力 | 典型标的影响 |
| --- | --- | --- | --- | --- |
| `FED` | 美联储（FOMC/点阵图/主席发布会/官员讲话） | 部分 | A | BTC / ETH / 黄金相关合约 / 风险资产 |
| `MACRO_DATA` | 通胀与就业（非农/CPI/核心CPI/PCE/ADP） | 是 | A | 同上 |
| `GEO_ENERGY` | 地缘与能源 | 否 | A/B | 黄金偏受益叙事；币圈偏风险偏好 |
| `GOLD_FLOW` | 央行买金 / 黄金 ETF 持仓 | 慢变量 | B | 黄金 |
| `CRYPTO_NATIVE` | 币圈专属雷与资金流 | 部分 | A | BTC/ETH 及山寨 |
| `TECH_SWAN` | 技术性黑天鹅（量子/协议级安全等） | 否 | A | 全市场加密资产 |

### 2.2 A 级爆点清单（必须内置模板）

系统预置事件模板（可后台增删），首版必含：

1. **FOMC 利率决议 + SEP/点阵图 + 主席发布会**  
   - 冬令时参考：决议约北京时间 03:00，发布会约 03:30（夏令时各提前 1 小时；以数据源时间为准，本地再换算）。  
   - 默认杀伤力：`A`；默认事件窗：决议前 30min → 发布会后 60min。
2. **非农 NFP**：每月第一个周五；看新增就业、失业率、平均时薪。
3. **CPI / 核心 CPI**。
4. **核心 PCE**。
5. **美联储主席讲话 / Jackson Hole / 官员鹰鸽转向**（半日历：有排期则入库）。
6. **地缘升级模板**（手动或快讯命中关键词触发）。
7. **美债拍卖异常 / 政府停摆 / 债务上限**（关键词 + 日历源）。
8. **币圈专属**：ETF 净流异常、24h 爆仓额阈值、交易所被盗/破产、稳定币脱锚、SEC 起诉、巨鲸/休眠地址、减半、硬分叉、量子/AI 安全、上币下架。

### 2.3 杀伤力与星级

| 等级 | 含义 | 默认风控姿态 |
| --- | --- | --- |
| `A` / 三星 | 全年顶级冲击 | 禁开仓 + 强告警；可选自动减仓 |
| `B` / 二星 | 中等冲击 | 禁开仓或降杠杆；告警 |
| `C` / 一星 | 关注即可 | 仅日历展示与可选提醒 |

### 2.4 事件窗（EventWindow）状态机

```
SCHEDULED ──(T-pre_alert)──▶ ALERTING ──(T-window_start)──▶ IN_WINDOW
                                                              │
                         ◀──── CLOSED ◀────(T-window_end)─────┘
突发类：INGESTED ──▶ CLASSIFIED ──▶ ALERTING / IN_WINDOW（立即）──▶ CLOSED
```

---

## 3. 功能需求

### 3.1 经济日历（P0）

**描述**：聚合宏观发布日程，统一为北京时间展示，支持按等级筛选。

**需求条目**

| ID | 需求 | 优先级 |
| --- | --- | --- |
| NI-CAL-01 | 同步未来 ≥14 天、历史 ≥7 天经济日历 | P0 |
| NI-CAL-02 | 字段：事件名、国家、预测值、前值、公布值、星级、原始时区、北京时间、来源 | P0 |
| NI-CAL-03 | 夏令时/冬令时自动换算；禁止写死单一偏移而不校验源时区 | P0 |
| NI-CAL-04 | 每周日可生成「下周 A/B 级事件摘要」（API + 前端卡片） | P0 |
| NI-CAL-05 | 用户可为事件模板设置提前推送：30/15/5 分钟（可多选） | P0 |
| NI-CAL-06 | 支持手动添加/屏蔽事件 | P1 |

### 3.2 快讯与突发入库（P1）

**描述**：多源快讯归一为 `NewsItem`，按分类与关键词打标签；**不驱动自动开仓**。

| ID | 需求 | 优先级 |
| --- | --- | --- |
| NI-NEWS-01 | 统一模型：`id, source, title, body, url, published_at, category, tags[], severity, raw` | P0 |
| NI-NEWS-02 | 关键词规则引擎（可配置）：脱锚、被盗、SEC、ETF outflow、quantum 等 → 分类+等级 | P0 |
| NI-NEWS-03 | 去重：同标题指纹 / 同源 id / 时间窗近似去重 | P0 |
| NI-NEWS-04 | 来源适配器可插拔；单源失败仅降级该源 | P0 |
| NI-NEWS-05 | 可选：将高 severity 突发写入事件窗（立即 IN_WINDOW） | P1 |
| NI-NEWS-06 | 可选：摘要送 AI 做「环境影响」结构化输出（risk_bias: risk_on/risk_off/unknown），超时则丢弃 | P2 |

### 3.3 确认数据（资金真伪）（P0/P1）

原素材原则：**标题看热闹，数据看真伪**。

| ID | 需求 | 数据 | 优先级 |
| --- | --- | --- | --- |
| NI-CFM-01 | BTC 现货 ETF 每日净流入/流出 | SoSoValue / Farside 等公开源（适配器） | P0 |
| NI-CFM-02 | 净流绝对值或连续 N 日流出超阈值 → 告警 | 配置项 | P0 |
| NI-CFM-03 | 24h 爆仓额 / 多空比 | CoinGlass 或等价公开 API | P1 |
| NI-CFM-04 | FedWatch（或 CME 利率定价）下次会议降息/加息/按兵概率 | 公开页解析或第三方 API | P0 |
| NI-CFM-05 | 概率单次跳变 ≥ 配置阈值（默认 10pct）→ 告警 | — | P0 |
| NI-CFM-06 | 黄金 ETF 持仓 / DXY（若标的含黄金相关） | P2 |

### 3.4 事件窗硬风控（P0）— 与宿主联动

**严禁**：仅弹窗而策略仍照常开仓。  
**必须**：写入 `RiskGuard` 可消费的约束。

| ID | 需求 | 优先级 |
| --- | --- | --- |
| NI-RSK-01 | 全局开关 `news_intel.enabled`；子开关 `enforce_risk`（强制风控） | P0 |
| NI-RSK-02 | IN_WINDOW 且等级≥A：默认 `block_new_entries=true` | P0 |
| NI-RSK-03 | 可配置：窗口内 `max_leverage` 上限、`max_notional` 收紧系数 | P0 |
| NI-RSK-04 | 可配置：窗口开始时对存量仓 `reduce_ratio`（0=只告警不减仓；默认 0） | P1 |
| NI-RSK-05 | 数据公布前 `slippage_guard_sec`（默认 60s）：禁止市价开仓；平仓/止损不受限 | P0 |
| NI-RSK-06 | 与 Kill Switch / 对账未通过 / AI 熔断等现有红线叠加时，取更严者 | P0 |
| NI-RSK-07 | 每次拦截写 `audit_log`：`event_key=news_intel.block_*` | P0 |

**检查顺序建议（插入宿主风控链）**

1. Kill Switch  
2. 对账 / Ready  
3. **NewsIntel 事件窗约束**  
4. 原有白名单 / 冷却 / 敞口 / 价格合法性  
5. 下单

### 3.5 告警与通知（P0）

| ID | 需求 | 优先级 |
| --- | --- | --- |
| NI-NTF-01 | 复用宿主 `Notifier`（本地日志 / webhook） | P0 |
| NI-NTF-02 | 事件类型：`calendar.pre_alert` / `window.open` / `window.close` / `news.high_severity` / `etf.flow_alert` / `fedwatch.jump` | P0 |
| NI-NTF-03 | 前端 Dashboard 增加「本周事件」与「情报条」 | P0 |
| NI-NTF-04 | 强提醒策略：操作系统通知（Windows toast）可选 | P1 |

### 3.6 前端页面（P0）

新增导航：**消息情报**（`/news`）。

| 区块 | 内容 |
| --- | --- |
| 本周日历 | 时间轴 / 表格；A 级高亮；倒计时；事件窗状态 Tag |
| 快讯流 | 最新 N 条；分类过滤；severity 色标 |
| 确认面板 | ETF 净流spark线；FedWatch 概率；可选爆仓额 |
| 风控姿态 | 当前是否 IN_WINDOW、生效中的约束只读展示 |
| 设置 | 源开关、阈值、提前量、是否强制禁开仓 |

Dashboard 顶栏增加 Tag：`News: IDLE | ALERT | IN_WINDOW`。

---

## 4. 数据源分层与适配器

### 4.1 分层策略（对应原素材渠道，改为工程约束）

| 层级 | 定位 | 本版态度 |
| --- | --- | --- |
| L0 原数据源 | BLS / BEA / Fed 官网 PDF | P1：深链跳转；可选抓取公布值 |
| L1 定价确认 | CME FedWatch | P0 |
| L2 中文聚合日历/快讯 | 金十等（需合规评估 TOS） | P0：优先官方/开放 API；无 API 则先手动 ICS/CSV 导入 |
| L3 英文快讯 | X 账号 / Tree News 等 | P2：可选，注意 ToS 与稳定性 |
| L4 币圈数据 | SoSoValue、Farside、CoinGlass、Whale Alert | P0–P1 按 3.3 |
| L5 付费终端 | Bloomberg / Reuters | 不做；预留 `PaidTerminalAdapter` 接口 |

### 4.2 适配器接口（后端）

```text
NewsSourceAdapter
  - name: str
  - fetch_calendar(start, end) -> list[CalendarEvent]
  - fetch_news(since) -> list[NewsItem]          # 可选
  - fetch_confirm_metrics() -> list[ConfirmMetric]  # 可选
  - health() -> SourceHealth
```

**约束**

- 所有适配器必须有超时（默认 8s）、重试（≤2）、熔断（连续失败 N 次暂停 15min）。
- 原始响应落 `raw_payload` 表或对象存储路径，便于审计。
- 禁止在适配器内下单或改风控；只产数据。

### 4.3 首版建议启用的最小源集合（MVP）

1. **日历**：可导入的公开经济日历（CSV/ICS）+ 内置 A 级模板排期（手工维护 FOMC 日期亦可）。  
2. **FedWatch**：一个可用的公开数据适配器。  
3. **ETF 净流**：Farside 或 SoSoValue 之一。  
4. **快讯**：可先做「手动粘贴入库 / Webhook 推入」以打通链路，再接聚合站。

> 说明：若某第三方禁止爬取，需求仍保留「适配器位」，实现改为官方 API、用户粘贴或付费源，不阻塞风控主链路。

---

## 5. 与宿主架构的集成

### 5.1 模块位置

```
Trading Runtime
  ...
  NewsIntelRuntime
    ├── CalendarSyncJob
    ├── NewsIngestJob
    ├── ConfirmMetricsJob
    ├── EventWindowManager  ──▶ SharedBus.news_state
    └── RiskBridge          ──▶ RiskGuard 查询接口
  ...
```

目录建议：

```text
backend/app/core/news_intel/
  __init__.py
  models_ext.py          # 或并入 models.py
  taxonomy.py            # 分类/关键词
  calendar_sync.py
  news_ingest.py
  confirm_metrics.py
  event_window.py
  risk_bridge.py
  adapters/
    base.py
    fedwatch.py
    etf_flow.py
    calendar_csv.py
    webhook_news.py
backend/app/api/news_intel.py
frontend/src/pages/NewsIntel.tsx
```

### 5.2 SharedBus 状态（示例）

```json
{
  "news_intel": {
    "enabled": true,
    "phase": "IN_WINDOW",
    "active_events": [
      {
        "id": "...",
        "title": "FOMC Rate Decision",
        "category": "FED",
        "severity": "A",
        "window_end": "2026-12-11T04:30:00+08:00"
      }
    ],
    "constraints": {
      "block_new_entries": true,
      "max_leverage": 3,
      "slippage_guard": true
    },
    "updated_at": "..."
  }
}
```

### 5.3 API（初稿）

| Method | Path | 说明 |
| --- | --- | --- |
| GET | `/api/news/calendar` | 查询日历（from/to/severity） |
| GET | `/api/news/week-summary` | 本周/下周 A·B 级摘要 |
| GET | `/api/news/feed` | 快讯列表 |
| GET | `/api/news/confirm` | ETF / FedWatch / 爆仓等 |
| GET | `/api/news/state` | 当前 phase 与生效约束 |
| PUT | `/api/news/settings` | 开关、阈值、提前量、源启用 |
| POST | `/api/news/events` | 手动创建事件 |
| POST | `/api/news/webhook/ingest` | 外部快讯推入（本地 token） |
| POST | `/api/news/calendar/import` | CSV/ICS 导入 |

全部仅绑定 `127.0.0.1`。

### 5.4 数据表（SQLite）

- `ni_calendar_events`
- `ni_news_items`
- `ni_confirm_metrics`
- `ni_event_windows`
- `ni_source_health`
- `ni_settings`（或并入现有 settings）

---

## 6. 配置项与默认值

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `news_intel.enabled` | `true` | 模块总开关 |
| `news_intel.enforce_risk` | `true` | 是否对开仓强制约束 |
| `news_intel.pre_alerts_min` | `[30,15,5]` | 提前提醒分钟 |
| `news_intel.a_window_before_min` | `30` | A 级窗开始（事件前） |
| `news_intel.a_window_after_min` | `60` | A 级窗结束（事件后） |
| `news_intel.slippage_guard_sec` | `60` | 公布前后禁市价开仓 |
| `news_intel.block_entries_min_severity` | `A` | 禁开仓最低等级 |
| `news_intel.reduce_ratio` | `0` | 进窗自动减仓比例 |
| `news_intel.etf_outflow_alert_usd` | `5e8` | 单日净流出告警阈值 |
| `news_intel.fedwatch_jump_pct` | `10` | 概率跳变告警 |
| `news_intel.calendar_poll_min` | `60` | 日历同步周期 |
| `news_intel.news_poll_sec` | `30` | 快讯轮询（有源时） |
| `news_intel.confirm_poll_min` | `15` | 确认数据轮询 |

---

## 7. 风控与合规注意

1. **消息面从不直接下开仓单**；最多提供 `risk_bias` 供 AI/UI 展示。  
2. 止损、减仓、Kill Switch 优先级高于一切情报结论。  
3. 第三方源须评估服务条款；默认提供「导入/Webhook」以免强依赖爬虫。  
4. 不在 UI 宣称“跟新闻就能盈利”；文案定位为**风险事件管理**。  
5. 所有自动减仓必须 `reduceOnly`，并走现有意图日志与保护单流程。

---

## 8. 里程碑

### M1 — MVP（建议 1–2 周）

- 日历导入 + 内置 A 级模板  
- EventWindowManager + RiskGuard 禁开仓  
- Dashboard Tag + `/news` 基础页  
- Notifier 预提醒  
- FedWatch 或 ETF 净流至少 1 个确认源  

### M2

- 快讯 Webhook + 关键词分类  
- ETF + FedWatch 双确认  
- 周摘要、源健康度  
- 设置页完善  

### M3

- 爆仓/巨鲸等币圈数据  
- 可选 AI 环境影响结构化摘要  
- 更多日历自动源  
- 与回测引擎：事件窗内样本标记（研究用）  

---

## 9. 测试要点

| 用例 | 期望 |
| --- | --- |
| 导入含 FOMC 的日历 | 北京时间正确；进窗前后 `phase` 切换 |
| `enforce_risk=true` 且 IN_WINDOW | 策略开仓被拦截并审计 |
| `enforce_risk=false` | 仅告警，可开仓 |
| 公布前 60s 市价开仓 | 拒绝；市价平仓/止损允许 |
| 日历源超时 | 不影响已调度窗口与本地风控 |
| ETF 流出超阈值 | 告警，不自动开空（除非未来单独策略订阅） |
| Kill Switch 开启 | 叠加后仍全阻断 |
| Dry-Run | 全链路可演示，无真实外部下单 |

---

## 10. 验收清单（产品签字用）

- [ ] 未来 14 天日历可查，A 级事件高亮  
- [ ] 提前 30 分钟告警可配置且能触发  
- [ ] 事件窗内新开仓可被硬拦截  
- [ ] 顶栏可见 News 状态  
- [ ] 至少一种确认数据可视化  
- [ ] 审计日志可按 `news_intel.*` 过滤  
- [ ] 文档与 `Gate-v1.0.x` 职责划分无冲突（AI 不做硬风控）  

---

## 11. 从 `xw.md` 到需求的映射（追溯）

| 原稿内容 | 需求落点 |
| --- | --- |
| 六类新闻 | §2.1 EventCategory |
| A 级爆点清单 | §2.2 模板 + §3.1 日历 |
| 抢速度渠道分层 | §4 数据源分层与适配器 |
| 日历提前 30 分钟 | NI-CAL-05 / 配置项 |
| FedWatch 看概率跳变 | NI-CFM-04/05 |
| ETF/爆仓确认资金 | NI-CFM-01–03 |
| 公布前别挂市价单 | NI-RSK-05 |
| “消息面决定方向…” | 产品原则：方向仅展示；执行只做防守约束 |

---

## 12. 开放问题（需产品确认）

1. 首版标的范围：仅 Gate 合约（BTC/ETH）还是也要服务「黄金/伦敦银」外盘（宿主暂无外盘通道）？  
2. 事件窗默认是「只禁开仓」还是「禁开仓 + 自动减仓」？（本稿默认减仓比例 0）  
3. 快讯源是否接受先做 Webhook、暂不爬中文站？  
4. 是否需要把 NewsIntel 约束暴露给回测，做“避开事件窗”的策略对比？  

---

**一句话**：本 PRD 把「看什么新闻、从哪看、怎么躲」落成 Gate 内可开发的 **日历 + 情报入库 + 事件窗硬风控** 模块，而不是内容口播稿。
