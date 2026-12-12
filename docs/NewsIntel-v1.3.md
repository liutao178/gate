# NewsIntel v1.3：宏观数据发布日历

**日期：2026-12-12**
**涉及：`backend/app/core/news_intel/adapters/economic_calendar.py`（新增）、`runtime.py`、`defaults.py`**
**前置：`docs/NewsIntel-v1.2.md` 的窗口 / 约束 / 处置架构不变，本稿只补"数据从哪来"。**

---

## 1. 先纠正一个前提：FED 那条线已经是真源

`runtime.py` 的日历 tick 里本来就在调 `fomc_calendar.sync_fomc_to_db()`（抓 federalreserve.gov 的
FOMC 会议表），另有 `fed_rss` 拉 FOMC 声明 RSS。所以"日历全是假数据"的说法不对。

真正缺的是两块：

| 缺口 | 状态 |
| --- | --- |
| **宏观数据发布日历**（CPI / NFP / PCE / GDP / Retail Sales / Claims） | 本稿修复 |
| **crypto 快讯**（现在只有手动推入 + Webhook） | 未做，见 §5 |

修之前那三条 `templates.py` 记录是**近似模板**（"下个月第一个周五"），而且
`reference_only=True` —— 也就是说它们**连窗口都不会生成**，只是日历里的一行参考。

## 2. 源实测结论（本机，2026-12-12）

| 源 | 结果 | 结论 |
| --- | --- | --- |
| ForexFactory 周历 JSON | 200，103 条/次，含 `impact` | 采用 |
| BLS 官方 `bls.ics` | **403**（Akamai "robots/bots"） | 放弃，别再试 |
| Cointelegraph RSS | 200，20 条/次 | 可用于快讯（§5） |
| The Block RSS | **403**（Cloudflare 按 IP） | 放弃 |
| 开发期连拉 3 次 FF | **429** | 必须节流 + 退避（已实现） |

**规律**：官方统计局与大媒体按出口 IP 封爬虫，换 UA 没用（和已删除的 CME FedWatch 探针同因，
`CLAUDE.md` §6 有记录）。所以本稿不再引入任何"抓官网"的路径。

## 3. 实现（`adapters/economic_calendar.py`）

### 3.1 过滤：比抓取更重要

每条 A 窗口都禁开仓、每条 B 窗口都压杠杆到 3x。整周 103 条直接入库 = 一天几十个 COOLDOWN
≈ 永久禁开仓。所以只保留：

| 条件 | 值 |
| --- | --- |
| 国家 | `country == "USD"` |
| 影响 | `High → A`、`Medium → B`（Low / Holiday 丢弃） |
| 家族白名单 | CPI、PPI、PCE、NFP、GDP、Retail Sales、Unemployment Claims（加一行即可扩展） |
| 剔除 | FOMC / Federal Funds Rate / Fed Chair / Fed Member 等（官方 adapter 已覆盖，否则重复建窗） |

实测本周（2026-12-12 抓到的 payload）：

```
rows=103  usd=29  kept=1  fed=5  impact=19  family=1  dup=3
  A  2026-12-10 13:30 UTC  ff:CPI:202612101330  Core CPI m/m
```

一条 CPI（`m/m`+`y/y`+`Core` 四个变体合并成一条），FOMC 那 5 条与 19 条 Low 全被挡掉。
`stats` 会写进 `ni_source_health.detail`，所以"日历突然变空"是可查的，不是静默。

### 3.2 `external_id`：`ff:<FAMILY>:<YYYYmmddHHMM>`（UTC）

- 稳定：同一发布每周同一时间 → 同一个 id；
- 天然合并 `m/m` / `y/y` 变体（同家族同分钟只留一条，优先更高 severity，其次 `m/m`）；
- 事件改期 = 新 id，旧行自然过期（`sync_from_calendar` 只看未来 14 天）。

不用自增或整行哈希（一改就重复建窗）。

### 3.3 时间与字段

`date` 带 `-05:00` 偏移，`parse_ff_date()` 统一转 **naive UTC**（与 `TimeSync.now()`、
`compute_window_bounds()` 一致）。`reference_only=False`（否则不会建窗口），
`category=MACRO_DATA`、`scope=ALL`、`timezone=UTC`，`forecast` / `previous` 原样保留供确认环节使用。

### 3.4 节流与退避（本机被 429 教育出来的）

- 成功拉取后 **4 小时内不再拉**（周历数据，一周只变一次）；
- 失败按 **30m → 1h → 2h → 4h → 6h** 退避，期间 `sync_ff_calendar_to_db` 直接返回
  `{"skipped": "backoff"}`，不发请求；
- 失败只写 `NiSourceHealth`（`STALE`→3 次后 `UNAVAILABLE`）并 **不打断日历 tick**（`runtime` 里 try/except）。

真实日志（开发期被我自己的探测打到 429）：

```
forex factory calendar sync failed (HTTPStatusError); next attempt in 1800s:
  Client error '429 Too Many Requests' for url 'https://nfs.faireconomy.media/ff_calendar_thisweek.json'
```

### 3.5 信任度：只夹取，不升级

FF 是**周级**数据 + 4 小时刷新，所以"几小时没拉到"没有任何信息损失，不能因此报 STALE。规则：

- 通用 `data_trust`（`OK / STALE(<6h,P1) / UNAVAILABLE(≥6h,P0)`）保持原样；
- 另外：`forex_factory` 连续超过 `stale_after_hours`(6h) 未成功 → 把 `OK` 夹到 `STALE`（P1
  `ni-trust-ff-stale`），**永不**升到 `UNAVAILABLE`；
- `ff_calendar_enabled=false` 时完全不参与。

这样"CPI 窗口一整周静默消失"会在 6 小时后报警，而一次 429 不会。

### 3.6 开关

`ni_settings.ff_calendar_enabled`（默认 `true`，`defaults.py`），与 `fed_fomc_enabled` 同级。

## 4. 验证

```powershell
cd backend
.\.venv\Scripts\python -m pytest tests/unit/test_news_ff_calendar.py -q   # 9 passed
.\.venv\Scripts\python -m pytest tests/unit tests/chaos -q                # 120 passed
.\.venv\Scripts\python -m ruff check app tests scripts
```

`tests/unit/test_news_ff_calendar.py`（9 例）：

- `parse_ff_date` 的偏移换算 / 无效值；
- 过滤：只留 USD + High/Medium + 白名单；FOMC、演讲、Holiday、EUR、ISM 全被挡；
- CPI 四个变体合并成 1 条（`dup=2`），`stats` 计数正确；
- id 稳定且与顺序无关，跨月只换时间戳；
- `Medium → B`；
- `sync` 入库 + 幂等（第二次 `updated` 而非 `created`）+ 健康明细 `kept=3`；
- 空 payload → 抛错并把源标成不健康（不假装成功）；
- 429 → 退避生效（10/20/25 分钟都不再发请求，+31 分钟才重试）；
- FF 停更 8h → `data_trust=STALE`；4h（正常刷新间隔）→ 不降级；关掉开关 → 不参与。

**live 端到端**：本周 payload 已用真实数据跑通过 `parse_events`（见 §3.1 的计数）。最后一次
`sync_ff_calendar_to_db` 因开发期连拉触发 429 未能入库——这正是 §3.4 要解决的问题，等退避
（30 分钟起）结束后会自动补上。

手动补一次（`--force` 会绕过 4h 窗口与退避，只在需要立即验证时用）：

```powershell
cd backend
.\.venv\Scripts\python -m scripts.sync_news_calendar           # 尊重节流
.\.venv\Scripts\python -m scripts.sync_news_calendar --force   # 立即重拉
```

实测输出（2026-12-12，429 未解除时）：

```
templates     : 2
fomc          : ok created=0 updated=32 total=32     ← 官方源正常，幂等更新
macro releases: skipped / FAILED 429 (退避中)
```

## 5. crypto 快讯：RSS → 已有分类器

### 5.1 实现

`adapters/crypto_rss.py`：Cointelegraph RSS（实测 200，30 条/次）→ 复用 `fed_rss.parse_rss` 与
`SeenItemIds`（解析 / 去重同一套），`runtime._maybe_crypto_rss` 每 `crypto_poll_sec`(180s) 拉一次：

| 环节 | 处理 |
| --- | --- |
| 正文 | 共享解析器新增 `description`（CDATA 去 HTML），因为 hack/脱锚 的措辞常在正文里 |
| 分类 | `taxonomy.classify_headline(title, body)` —— hack / depeg / SEC / quantum 那套规则不变 |
| 门槛 | 只处理 `severity ∈ {A,B}`；`published_at` 超过 `crypto_rss_max_age_hours`(6h) 的丢弃（长时间宕机不重放旧闻） |
| 落地 | 写 `ni_news_items`，`review_status="pending"` + P2 `news.crypto_candidate`；**默认不建窗口** |
| 去重 | 每源一个 `SeenItemIds`，首次只 bootstrap 不重放 |
| 健康 | 每源写 `ni_source_health`，一个源挂掉不影响另一个 |

### 5.2 为什么默认不自动建窗

开启前用真实 feed 量过：整批 30 条里 **9 条被判 A**，其中 8 条是 "quantum" 主题
（`TECH_SWAN`）。每条 A 都会开一个 30 分钟 COOLDOWN ⇒ 一天能把交易时段淹掉。
`open_cooldown_from_news` 自带的两个降噪闸门（confidence < medium 转复核、同 reason 24h 内 ≥3 次转复核）
挡不住"第一天就来 8 条"。

所以自动源默认走**「入库 + 复核队列」**：行会出现在已有的 pending 复核接口
（`GET /api/news/...pending`、`POST .../review`），由人确认；想自动处置就显式打开
`crypto_rss_auto_window=true`。加 6 小时时效窗后再测：最近 6h 的 A/B 候选是 **0 条**，
说明噪声主要来自早期积压，而不是实时流。

### 5.3 配置

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `crypto_rss_enabled` | `true` | 总开关（默认只入库） |
| `crypto_poll_sec` | `180` | 轮询间隔，API 下限 60（`ge=60`） |
| `crypto_rss_auto_window` | `false` | 打开后 A/B 命中自动开 COOLDOWN |
| `crypto_rss_max_age_hours` | `6` | 超过这个年龄的条目丢弃，API 下限 0 |

以上 4 个键加 `ff_calendar_enabled` 都必须在 `api/news_intel.py:SettingsIn` 里声明，否则
`PUT /api/news/settings` 会返回 200 而**什么都不改**（Pydantic 丢掉未声明字段、`save_settings` 丢掉
`DEFAULTS` 以外的键，两层都是静默的）。回归用例 `test_news_settings_api.py` 守着这条。

### 5.4 验证

```powershell
cd backend
.\.venv\Scripts\python -m pytest tests/unit/test_news_crypto_rss.py -q   # 8 passed
.\.venv\Scripts\python -m pytest tests/unit/test_news_settings_api.py -q # 10 passed
.\.venv\Scripts\python -m pytest tests/unit tests/chaos -q                # 138 passed
```

覆盖：解析器带描述且去 HTML、单源失败隔离、首次只 bootstrap、新 hack/depeg 入库为 pending 且**无窗口**、
`auto_window=true` 时确实开 COOLDOWN、重复 guid 与超龄条目被丢弃、普通行情稿不入库、健康行上报；
以及 `test_news_settings_api.py`（9 例）的 PUT/GET 往返与 `crypto_poll_sec` 下限。

### 5.5 评审修复（2026-12-12）

**① 5 个新开关在 API 里不存在（真 bug）**

`SettingsIn` 没有这 5 个字段 → PUT 静默丢弃；而 `_mask_settings` 是 `dict(cfg)`，GET 照样把它们
原样吐出来。于是状态变成“读得到、提交返回成功、值永远不变”——其中 `crypto_rss_auto_window`
恰好是个危险开关，看起来能开能关，实际挪不动。已补上 5 个字段（`crypto_poll_sec ge=60`、
`crypto_rss_max_age_hours ge=0`），并新增 `tests/unit/test_news_settings_api.py`（9 例）覆盖
schema → `save_settings` → `load_settings` → mask 全链路；已反向验证：删掉字段时 3 条用例直接失败。

**② FF 陈旧阈值与自己的刷新间隔不匹配**

原来用 `stale_after_hours`(6h) 判一个 `REFRESH_SEC=4h` 的源，余量只有 2 小时；一旦有人为了新闻
新鲜度把该全局参数调到 3h，FF 会永久 STALE 并反复发 P1，而它其实工作正常。改为
`ff_horizon_h = max(stale_after_hours, 2 × REFRESH_SEC/3600)`（默认 8h），并补用例：
`stale_after_hours=3` + 4.5h 未拉取 → 仍然 OK。

**③ 其它**：`crypto_rss.py` docstring 混了中文（已改回纯英文）；“本周过滤后 0 条”仍按失败处理
（有每周失业金申请兜底，极罕见；健康卡变红正是想要的信号，不改）。

**④ 守卫改成集合差（评审第二轮）**

原用例只白名单了本轮新增的 5 个键，而 `DEFAULTS` 里另有 12 个键没在 `SettingsIn` 声明 —— 也就是
下一次加 adapter 时这条测试不会替你拦。现在改成：

```python
missing = set(DEFAULTS) - set(SettingsIn.model_fields) - READ_ONLY_BY_DESIGN
```

其中 5 个操作员该调的补进了 schema（`block_entries_min_severity` / `stale_after_hours` /
`etf_outflow_alert_usd` / `slippage_guard_before_sec` / `slippage_guard_after_sec`）；7 个列为
只读设计：`calendar_poll_min`、`confirm_poll_min`（直接决定对 federalreserve.gov / Farside 的请求频率）、
`lease_ttl_sec`、`lease_heartbeat_sec`、`tick_sec`、`atr_period`、`atr_timeframe`。
已反向验证：往 `DEFAULTS` 里加一个假键，用例立刻报 `PUT would silently drop ['future_adapter_knob']`。

**⑤ `crypto_rss_max_age_hours = 0` 被 falsy 回退吞掉**

`float(cfg.get(...) or 6)` 会把“存了 0”变成 6 小时。两处都改成显式判空，schema 也从 `ge=0` 收紧到
`gt=0`（0 没有合理语义：要么用默认，要么给个正数）。

**⑥ 前端入口**

消息情报设置抽屉新增五个控件（宏观发布日历 / crypto 快讯 / 轮询间隔 / 最大时效 / 快讯命中自动进窗），
`crypto_rss_auto_window` 打开时要求输入 `CONFIRM AUTO-WINDOW`（与 `enforce_risk` 同款二次确认）。
`block_entries_min_severity` / `stale_after_hours` / `etf_outflow_alert_usd` 仍是 API-only（进阶阈值，记在 G-17）。

### 5.7 第三轮评审收尾

- **`etf_outflow_alert_usd` 也在用 falsy 兜默认值**：`or 5e8` 会把“存了 0”（= 任何流出都告警）
  静默变成 5 亿。已改成显式判 None；并补一条行为用例：阈值 0 + 1,000 USDT 流出 → 必须发
  `etf.flow_alert`，而默认阈值下同一笔必须静默。已反向验证（换回 `or` 时该用例失败）。
- **`slippage_guard_before/after_sec` 是死参数**（`app/` 里零处读取，`System-Feature-List.md` §15.7 标 💤），上一轮把它们
  “认证”成可写等于给一个没读取方的旋钮盖章。已从 `SettingsIn` 撤回，并在测试的 `READ_ONLY_BY_DESIGN`
  里注明“not implemented yet”。
- `System-Feature-List.md`：G-09 从“无真实源”改为“FOMC 官方 + FF 周历 + Cointelegraph RSS，
  仍无付费级快讯推送”；内置模板一行降级为“兜底”；G-17 与 §15.7 同步。

### 5.6 明确不做的

- The Block RSS / BLS `.ics`：403（按出口 IP），见 §2；
- CryptoPanic：免费档已停，不引入付费依赖；
- 任何"伪装 UA 抓官网"的方案：只会让 IP 更快进黑名单（`CLAUDE.md` §6）。
