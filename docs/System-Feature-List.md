# Gate AI Trader · 系统功能清单

**版本口径**：v1.0.9（含「防爆仓专项」）+ 2026-12-09/10 工程化改动（Alembic 迁移、SSE 实时推送、ruff/eslint/CI）  
**编写日期**：2026-12-07 · **最近核对**：2026-12-10（对照 `main` 提交 `1f4eff1`）  
**依据**：`backend/app`、`frontend/src`、`backend/tests`、`backend/scripts`、`backend/alembic` 源码核对，并整合 `Functional-Spec-v1.0.8.md`（逐模块行为细节）与 `Gate-v1.0.9-防爆仓专项.md`（强平防护设计与 Testnet 验证记录）。  
**用途**：一份"系统现在能做什么"的完整清单，按功能域列出每项能力、入口、关键参数与状态。需要更细的算法/时序，请跳转到上述两份文档对应章节。

> 核对口径：以核对当天的仓库代码为准，`cd backend; .\.venv\Scripts\python -m pytest tests/unit tests/chaos -q` → 应全绿（用例数随改动增长，以实际输出为准，文档里不写死）。
> 编码约定（含"哪些地方改了不会报错但结果会错"）见根目录 `CLAUDE.md`。
>
> **本次核对相对 2026-12-07 稿的主要修正**：数据库迁移改为 Alembic（§3.3/§21/§23）；仪表盘由双重轮询改为 SSE 推送（§1/§18/§20）；新增 `GET /api/trading/positions`、`GET /api/stream`、`klines?with_markers`（§19）；mock 模式启动即生成 500 根种子 K 线（§4）；交易链路与新闻源/告警全部 `trust_env=False`（§13/§14/§15.6/§17）；流水页四 Tab → 五 Tab（§20）；测试 55 → 78，新增 ruff/eslint/CI（§23）；`SECRETS_MASTER_KEY` 已删除（§22.5）；新增缺口 G-26（策略代码两份副本）（§24）。
>
> **2026-12-10 追加**：仪表盘事件流改为中文时间线并合并重复事件、附研判结果（`overview.recent_decisions`，§18/§19/§20）；测试 78 → 79（§23）。
> **2026-12-12 追加**：v1.0.10 行情可靠性（启动回填、降级真取价、自动处置默认开、UNKNOWN 意图释放）与 NewsIntel v1.3（FF 周历、Cointelegraph RSS、数据源开关进设置抽屉），**G-09 / G-11 / G-12 均已闭环**（§24.1）。

### 状态图例

| 标记 | 含义 |
| --- | --- |
| ✅ | 已实现，代码路径完整 |
| 🧪 | 已实现且已在 Gate Testnet（模拟交易）实测 |
| ⚠️ | 部分实现 / 有前提 / 行为与直觉不同 |
| 💤 | 参数或字段存在，但代码未使用 |
| ❌ | 未实现 |

---

## 目录

1. 系统总览
2. 运行模式与全局开关
3. 启动、就绪与进程保障
4. 行情模块
5. 策略模块
6. AI 研判模块
7. 风控模块（开仓前硬风控）
8. 强平防护模块（v1.0.9）
9. 下单与保护链路
10. 本地止损 / 止盈监控
11. 平仓、盈亏结算与残留清理
12. 对账与私有 WS 入账
13. Gate 客户端
14. 时间同步
15. 消息面模块（NewsIntel）
16. 回测模块
17. 告警与通知
18. 可观测性与运维
19. REST API 清单
20. 前端页面功能
21. 数据模型
22. 配置参数清单
23. 脚本与测试
24. 已知缺口与限制
25. 能力矩阵速览

---

## 1. 系统总览

**定位**：本机单用户、免登录的 Gate.io **USDT 永续合约**智能体量化交易系统。

```
行情 → 技术指标/策略信号 → (AI 研判) → 开仓前硬风控(含强平距离预检) → 意图落库
     → Gate 下单(限价) → 保护条件单 + 本地止损/止盈 → 对账 / 私有WS入账
                         ↑                                  ↑
        消息面事件窗(禁开/撤单/减仓/收紧)        强平防护监控(分级告警/自动降仓)
```

**设计第一原则**：任何单点故障不得造成不可控亏损——先写意图后下单、启动对账、无保护窗口限时、双通道止损、事件窗禁开、强平距离监控。

| 项 | 实况 |
| --- | --- |
| 后端 | Python 3.13 / FastAPI / SQLAlchemy(async) / Alembic / SQLite(WAL) / httpx / gate-ws / openai SDK / pandas+numpy；依赖锁定在 `requirements.lock`（CI 与本机同集合） |
| 前端 | React + Vite + TypeScript + Ant Design + lightweight-charts |
| 实时通道 | 仪表盘走 **SSE**（`GET /api/stream`，Gate 后端）；黄金后端无该端点，仍 5s 轮询 |
| 进程模型 | 单进程多 asyncio 任务，无外部队列 |
| 网络 | 仅绑定 `127.0.0.1:8000`（`bind_host` 非本机拒绝启动）；前端 `127.0.0.1:5173`；CORS 白名单仅这两个源 |
| 单实例 | 文件锁 `%LOCALAPPDATA%\gate-ai-trader\instance.lock`，重复启动直接退出 |
| 守护 | `watchdog.ps1`（计划任务每分钟）检查 `watchdog.heartbeat`，超 60s 未更新则重启 |
| 待机与恢复 | Windows 后端运行时临时阻止自动睡眠，允许熄屏，不改电源计划。事件循环中断超过 30 秒后阻止新开仓、丢弃旧策略信号，重连行情和私有流，检查当前交易环境时钟/认证、对账、行情新鲜度与 K 线回填；失败自动重试。`/health/ready` 的 `channels.sleep_prevented`、`resume_stage` 显示请求结果及恢复阶段。不能阻止手动睡眠、合盖或关机。 |
| 日志 | `.run\logs\`（stdout/stderr 重定向，无应用内文件日志）；`watchdog.ps1` 按大小轮转：自身 2 MB、应用日志 50 MB，保留 3 份归档。运行中的日志文件受 Windows 共享锁保护，只能重启后归档 |
| 启动脚本 | `start-all.ps1` / `stop-all.ps1`（一键，默认后台无窗口）；单独调试用 `start-backend.ps1` / `start-gold-backend.ps1` / `start-frontend.ps1` |

### 1.1 后台常驻任务

| 任务 | 周期 | 职责 |
| --- | --- | --- |
| `market_feed` | 0.5s | 行情采集、K 线聚合、策略评估、产生信号事件 |
| `gate-ws-feed` | 常驻 | Gate 公有 WS（ticker + K 线） |
| `private_feed` | 常驻 | Gate 私有 WS（orders/positions/usertrades） |
| `stop_monitor` | 0.2s + 1s REST | 本地止损/止盈判定（取最保守价） |
| `trading_orchestrator` | 事件驱动 | 自动信号先核对杠杆、订单数、持仓数、单品种和总敞口是否容纳最小订单；不足时 `SKIPPED_PRECHECK`，不消耗 AI 预算。通过后仍执行 AI → 完整风控 → 下单。决策快照展示限制项、模型错误分类与耗时，不记录异常正文。 |
| Gate 单向持仓归属 | TESTNET/LIVE 同品种只允许一个持仓，不叠加、不借反向开仓平掉其他策略。AI 前检查本地仓位与挂单，发单锁内复核交易所仓位、普通单和条件单；查询失败禁止开仓。失联、重复归属或开仓时间不符时隔离，需人工核对。平仓后复查所属保护单，已记账的平仓也清理。整仓平仓有匹配的交易所净盈亏时优先使用，不重复扣费。 |
| `reconcile` 循环 | 30–300s（默认 60s） | 周期对账、超时撤限价单、权益同步、保证金监控 |
| `liq 监控` | `liq_monitor_interval_sec`（默认 5s，≥1） | 逐仓位强平距离评估，必要时自动降仓 |
| `watchdog_hb` | 15s | 写心跳、检查 NewsIntel Runtime、必要时重同步时钟 |
| `news_intel_runtime` | 5s | 日历→窗口、COOLDOWN、lease、确认数据、归档 |
| `notifier_daily` | 每日 08:00 | 日报 |
| `gate write worker` | 队列 | 串行下单/撤单，限速 + 429 退避；由 `ensure_worker()` 按事件循环重建，shutdown 时 `stop_worker()` 收尾 |
| SSE 快照流（按浏览器连接，非全局任务） | 1s 检查签名、≤5s 强制推帧、20s 心跳注释 | 推送 `{overview, ready}`；`EventSource` 自带重连 |

---

## 2. 运行模式与全局开关

### 2.1 执行模式 `execution_mode`

| 模式 | 行为 | 交易所写入 |
| --- | --- | --- |
| `DRY_RUN`（默认） | 本地模拟即时成交、本地模拟持仓；对账恒通过 | ❌ |
| `TESTNET` | 签名调用 Gate 模拟交易 | ✅ |
| `LIVE` | 签名调用 Gate 实盘 | ✅ |

### 2.2 切换约束

- ✅ `TESTNET`/`LIVE` 保存时自动强制 `mock_market=false`（前端开关同步禁用）。
- ✅ 切 `LIVE` 必须带 `confirm_live="CONFIRM LIVE"` 并立即做签名健康检查（时钟偏移、合约账户只读），不通过则回滚模式；切 `TESTNET` 同样健康检查。
- ✅ `GRID_DYNAMIC` 策略在 LIVE 下禁止创建与启动。
- ✅ 切 LIVE 写审计 `CONFIRM_LIVE`；切换执行模式 / 手改权益时自动重置回撤峰值。
- ✅ 写入限流下限：下单间隔 ≥10ms、撤单间隔 ≥5ms（对应 Gate 官方 100/200 r/s 上限）。
- ✅ 切换 AI 供应商自动带出对应 `base_url`/`model` 预设（openai / deepseek）。
- ✅ 强平监控间隔 `liq_monitor_interval_sec ≥ 1`；强平相关阈值有顺序校验（`put_settings`：WATCH > WARN > CRITICAL > FLATTEN，且 `liq_target_distance_pct` 必须大于 WARN）。

### 2.3 行情源 `mock_market`

| 值 | 行情 | 私有 WS |
| --- | --- | --- |
| `true` | 内置随机游走（BTC 95000 / ETH 3500 / SOL 180） | 关闭 |
| `false` | Gate 公有 WS，断线 >30s 降级 REST | 开启（需 Key） |

**更换 Gate 账户**：不支持直接热换当前账户的密钥或地址。先暂停策略，核对两边交易所的持仓和普通、条件挂单，处理未完成订单，再切到 DRY_RUN。目标环境已有交易历史时，须停服备份并隔离历史后才能更换凭据（同账户轮换密钥也按此保护）。切回交易环境后等待对账成功再恢复策略。不要直接编辑数据库中的密钥。

### 2.4 一键急停 Kill Switch

`POST /api/trading/kill-switch`；前端右上角红色按钮（二次确认）。启用时：

1. ✅ 持久化 `kill_switch=true`（重启后仍生效）。
2. ✅ 所有 `RUNNING` 策略置 `PAUSED`。
3. ✅ 非 DRY_RUN：真实撤销交易所上**系统开仓单**（`text` 以 `t-` 开头且非 reduce-only；手动单/保护单/条件单不动），本地订单标 `CANCELED`（`cancel_reason=KILL_SWITCH`）；撤失败标 `UNKNOWN` 并 P0 告警 🧪。
4. ✅ 清空事件队列中的信号事件，保留 `STOP/CLOSE/KILL`。
5. ✅ 写审计；**不平已有仓位**（本地止损与交易所保护单继续生效）。
6. ✅ 开仓与平仓路径都先判 Kill Switch（优先级最高）。

解除：同接口 `enabled=false`；不会自动恢复策略（保持 PAUSED）。

---

## 3. 启动、就绪与进程保障

### 3.1 启动顺序（`main.py lifespan`）

```
bind_host 校验 → 实例文件锁 → Gate 字段映射自检
→ init_db：Alembic 升级到 head（老库先 stamp baseline）→ PRAGMA journal_mode=WAL（AUTOCOMMIT，不得在事务内）
→ boot_stage=BOOTING；TimeSync 校准（偏移>30s 且非DRY_RUN → CLOCK_SKEW 退出）
→ Gate 签名健康检查 → 启动 Notifier / MarketFeed / PrivateFeed / StopMonitor / Orchestrator / NewsIntelRuntime
→ 启动对账 Reconciler.run(BOOT) → 判定 READY
```

关闭顺序：停 stop_monitor / private_feed / market_feed → `gate_client.stop_worker()` → notifier → 释放实例锁。

| 判定 | 结果 |
| --- | --- |
| DRY_RUN | 直接 READY |
| 非 DRY_RUN 且签名 OK 且对账 OK | READY |
| 否则 | `GATE_UNVERIFIED` / `RECONCILE_REQUIRED`：禁止开仓 + P0 告警 |

`boot_stage`：`BOOTING → STATE_RESTORED → MARKET_DATA_WARM → READY`；异常分支 `CLOCK_SKEW` / `GATE_UNVERIFIED` / `RECONCILE_REQUIRED`。

### 3.2 `/health/ready` 的 `trading_ready`

总线 ready ∧ 未急停 ∧ `boot_stage=READY` ∧ 对账 OK ∧（DRY_RUN 或 Gate `VERIFIED`）。同时返回 Gate 状态/权限、时钟快照、对账摘要、429 次数、各通道心跳、AI 预算/熔断、NewsIntel 摘要。

### 3.3 其它保障

- ✅ 数据库迁移：**Alembic**（`backend/alembic/`，`init_db()` 启动时自动 `upgrade head`）。空库直接建；pre-Alembic 老库（有表无 `alembic_version`）自动 `stamp 5fad1b19ab96` 后升级；已纳管库直接升级。基线 `5fad1b19ab96`（v1.0.8 结构）+ `9f0f32b973b3`（回填并把 36 个历史 `ALTER` 列收紧为 `NOT NULL`）。原 `create_all` + `_COLUMN_MIGRATIONS` 已删除。
- ⚠️ 改 `models.py` 忘建迁移会**测试失败**：`tests/unit/test_alembic_migrations.py` 跑 `alembic check`。`alembic/env.py` 已开 `render_as_batch=True`（SQLite 改列/删列走重建表）；`backend/alembic.ini` 只能写纯 ASCII（Windows 下按 GBK 读，中文/破折号直接 `UnicodeDecodeError`）。
- ✅ 全新库启动不再因 WAL 报错：`PRAGMA journal_mode=WAL` 走 AUTOCOMMIT 连接，不能包在事务里。
- ✅ 内存态（K 线、`hard_stops`）重启后靠对账与持仓表重建。

---

## 4. 行情模块（MarketFeed）

| 功能 | 状态 | 说明 |
| --- | --- | --- |
| Mock 随机游走行情 | ✅ | `mock_market=true`，`market_source=mock`；启动即按当前价位生成 **500 根种子 K 线**（确定性随机、仅 mock），仪表盘与策略评估立刻有历史 |
| Gate 公有 WS（ticker + K 线） | 🧪 | 测试网地址 `wss://ws-testnet.gate.com/v4/ws/futures/usdt`（显式传 host，见 `gate_endpoints.py`） |
| 订阅币种 | ✅ | `allowed_symbols_json`（默认 BTC/ETH/SOL_USDT），最多 8 个 |
| K 线周期 | ✅ | 本地聚合 `5m/15m/1h/4h`；内存 `deque(maxlen=500)` |
| 行情过期保护 | ✅ | 超过 `max_market_data_age_ms` → `open_blocked_stale_market`，**只禁开仓**，止损/平仓不受影响 |
| WS 断线降级 | ✅ | 静默 >30s（含“连上但零消息”）→ P1 `WS_DISCONNECT` + 降级 REST；`_tick_rest` 取交易所真实 `mark_price/last_price`、不喂 K 线、限速 1 req/s；REST 真价**不解禁开仓**（fail-closed），恢复时 P1 + 自动补拉（v1.0.10 §2.3） |
| 信号触发 | ⚠️ | 周期边界后 2s 内评估，边界外 2% 概率抽样；去重键 `strategy:symbol:tf:最后K线ts:方向`，窗口 1s（G-14） |
| 事件队列 | ✅ | 容量 1000；满时 `STOP/CLOSE/KILL` 可挤掉最旧普通事件 |
| K 线历史回填 | ✅ | 启动从 `GET /futures/usdt/candlesticks` 回填 **300 根 × 5m/15m/1h/4h**（含 4h —— WS 不订阅它），失败退避重试；冷缓冲允许重建，就绪后不写历史；预热进度可见（顶栏 `预热 x/40`）（v1.0.10 §2.1） |

---

## 5. 策略模块

### 5.1 策略类型

| 类型 | 信号规则 | 主要参数（`params_json`） |
| --- | --- | --- |
| `EMA_PULLBACK` | 快线>慢线且 \|close−快线\|≤`pullback_atr_tol`×ATR 且 close≥快线 → LONG；镜像 SHORT | `ema_fast`=20 `ema_slow`=50 `atr_period`=14 `pullback_atr_tol`=0.5 `sl_atr_mult`=1.5 `tp_atr_mult`=2.5 |
| `RSI_REVERSAL` | RSI≤超卖 且 close≤布林下轨 → LONG；RSI≥超买 且 close≥上轨 → SHORT | `rsi_period`=14 `rsi_oversold`=30 `rsi_overbought`=70 `boll_period`=20（σ=2） |
| `GRID_DYNAMIC` | close≤下界 → LONG；≥上界 → SHORT；close<中轴×0.995 → LONG | `grid_lower` `grid_upper`（缺省取布林带）。⚠️ 区间信号，非多层挂单；**LIVE 禁用** |
| `CUSTOM_RULE` | `rules` 逐条比较，`combine` AND/OR，命中输出 `direction` | `rules:[{indicator,op,threshold}]`；前端无规则编辑器 |

- 可用指标：`close, ema_fast, ema_slow, atr, rsi, volume, volume_ma, boll_lower/mid/upper`；另含最近 5 根收益率。
- 指标算法：EMA(ewm)、ATR（TR 简单均值）、RSI（简单均值版，非 Wilder）、布林带、`volume_ma(20)`；少于 30 根返回 `not_ready`。
- ⚠️ 现货（spot）SHORT 信号被置 NONE，但无现货下单通路（G-13）。

### 5.2 策略字段与生命周期

| 项 | 说明 |
| --- | --- |
| 通用字段 | 名称、类型、市场、交易对、周期、AI 过滤开关、AI 最小间隔、自定义 Prompt(≤2000 字)、`risk_per_trade_pct`(默认 1%)、`target_leverage`、止损/止盈触发价类型(LAST/MARK/INDEX)、`protection_expiration_seconds`(≥86400，默认 7 天)、`version`、归档标记、累计交易/胜数/已实现盈亏 |
| 创建 | ✅ 默认 `PAUSED` |
| 编辑 | ✅ 须先暂停（RUNNING 返回 409），`version+1` |
| 启停 | ✅ |
| 归档 | ✅ 软删除（`archived=true` 且 PAUSED） |
| 试运行 `run-once` | ✅ `MANUAL_TEST` 事件，只分析+审计，**永不真实下单** |
| 反向信号平仓 | ✅ 可选参数 `exit_on_reverse_signal`（默认 false，回测同一开关；走 `evaluate_close`，不受 News 影响；平仓后不在同一事件反手） |
| 策略指标 | ✅ `strategy_metrics`，列表页显示最新 PF/回撤/样本数 |

---

## 6. AI 研判模块

| 功能 | 状态 | 说明 |
| --- | --- | --- |
| 角色边界 | ✅ | 只判断"是否放行 + SL/TP 的 ATR 倍数微调"；提示词禁止给出数量/杠杆/方向 |
| 输入 | ✅ | 指标快照、当前持仓概览、资金费率、策略自定义 Prompt |
| 输出 | ✅ | `approve` `confidence` `adjusted_sl_atr`∈[1.0,2.5] `adjusted_tp_atr`∈[1.5,6.0] `reasoning`（强制夹紧） |
| 供应商 | ✅ | openai（`gpt-4o-mini`）、deepseek（`deepseek-reasoner`）；兼容 OpenAI SDK，可自定义 base_url/model |
| 连通性测试 | ✅ | `POST /api/settings/test-openai` |
| 日预算 | ✅ | 调用数/Token/费用，超限 `AI_BUDGET_EXHAUSTED`；UTC 日重置 |
| 节流/并发/超时 | ✅ | `max(全局,策略)` 秒节流（`MANUAL_TEST` 不限）；`ai_max_concurrency`；`ai_timeout_ms`(8000) |
| 熔断 | ✅ | 连续失败 3 次 → 熔断 5 分钟，P2 告警 |
| 无 Key | ✅ | DRY_RUN：模拟研判(approve, conf 0.55)；TESTNET/LIVE：`AI_UNAVAILABLE` 拒绝开仓 |
| 调用失败 | ✅ | `BLOCK_OPEN`(默认) 拒绝；`LOCAL_RULES` 仅 DRY_RUN 生效（RSI<70 放行） |
| 每分钟调用上限 | 💤 | `ai_max_calls_per_minute` 未使用 |
| 费用估算 | ⚠️ | 固定单价 `(token数)×0.0000002`，与模型无关（G-23） |

---

## 7. 风控模块（开仓前硬风控 RiskGuard）

### 账户安全中心与风险模式

`/settings` 展示 Gate 主账户的日亏红线、实际敞口、交易就绪、对账、强平距离及交易所止损编号覆盖情况。缺失或超过 30 秒的快照不作正常状态展示。编号不等于已核实交易所挂单有效。高级风控设置默认折叠。黄金与策略实验室模拟账本不使用这些预设。

| 模式 | 单笔止损预算 | 组合止损预算 | 日亏上限 | 杠杆上限 |
|---|---:|---:|---:|---:|
| 自定义（默认） | 策略原值 | 不叠加预设 | 原设置 | 原设置 |
| 保守型 | 0.1% | 0.3% | 1% | 2× |
| 稳健型 | 0.25% | 0.5% | 2% | 3× |
| 进取型 | 0.5% | 1% | 3% | 5× |

预设需在非实盘环境选择并保存。按策略请求、单笔限额、组合剩余额度中的最小值定仓，仍受名义敞口等限制。已有仓位按入场至止损的潜在亏损占用预算，锁定利润不抵扣风险。未完结订单、过渡中仓位或无法核算止损时预设拒绝新增仓位。止损预算不覆盖滑点、手续费、跳空。切换不会自动修改旧仓；自动处置开关对存量仓位同样有效。切回自定义不会恢复以前较高的日亏和杠杆值。

实盘和进出实盘的同一次请求不能修改全局风控。须先按原有无在途订单、无持仓、策略已暂停等要求退出实盘，再单独调整。进入实盘和使用预设均要求强平预检、止损先于强平、自动降杠杆、强平自动处置及保护性平仓优先。首次升级使用 `CUSTOM`，不自动切换档位或交易环境。

### 7.1 两条路径

| 路径 | 检查 |
| --- | --- |
| 开仓 `evaluate_open` | 下列完整顺序 |
| 平仓 `evaluate_close` | 仅 Kill Switch；反向信号平仓走它，止损/止盈/减仓/强平降仓各走独立路径，天然不受 News 约束 |

### 7.2 开仓检查顺序与拒绝码

| # | 检查 | 拒绝码 |
| --- | --- | --- |
| 1 | 急停 | `KILL_SWITCH` |
| 2 | 对账未通过（非 DRY_RUN） | `RECONCILE_REQUIRED` |
| 3 | 行情过期 | `MARKET_STALE` |
| 4 | NewsIntel 约束（窗口/COOLDOWN 禁开、lease 过期、恢复失败锁、数据不可信+fail_closed、桥接异常） | `NEWS_WINDOW_BLOCK` / `NEWS_LEASE_EXPIRED` / `NEWS_RECOVERY_FAIL_CLOSED` / `NEWS_TRUST_FAIL_CLOSED` / `NEWS_BRIDGE_ERROR` |
| 5 | 杠杆超窗口杠杆帽（B 级） | `NEWS_LEVERAGE_CAP` |
| 6 | 幂等：`client_order_id` 已存在于意图/订单 | `DUPLICATE_INTENT` |
| 7 | 交易对不在白名单 | `SYMBOL_NOT_ALLOWED` |
| 8 | 持仓模式 `dual_plus` | `DUAL_PLUS_FORBIDDEN` |
| 9 | 目标杠杆 > `max_leverage` | `EXPOSURE_EXCEEDED` |
| 10 | 入场价非法 / 偏离标记价 > `max_price_deviation_pct` | `PRICE_INVALID` |
| 11 | \|资金费率\|>`funding_rate_max`；持仓成本预算（方向不利且临近结算，预计资金费 > 风险预算×比例）；资金费数据过期拒绝 | `FUNDING_TOO_HIGH` |
| 12 | 持仓数 ≥ `max_open_positions`；未终态订单 ≥ `max_open_orders`；今日订单 ≥ `max_orders_per_day` | `EXPOSURE_EXCEEDED` |
| 13 | 同 symbol 距上次下单 < `cooldown_seconds` | `COOLDOWN` |
| 14 | 止损缺失 / 方向错 / 距离不在 [`min_stop_distance_pct`, `max_stop_distance_pct`] | `STOP_INVALID` |
| 15 | 日亏损（比例或绝对值）、单策略日亏 | `DAILY_LOSS_LIMIT` |
| 16 | 策略连亏暂停、全局连亏暂停 | `COOLDOWN` |
| 17 | 最大回撤（权益相对峰值） | `DRAWDOWN_LIMIT` |
| 18 | 全部持仓未实现亏损合计 ≤ −`max_unrealized_loss_usdt` | `UNREALIZED_LOSS_LIMIT` |
| 19 | 保证金状态 `REDUCE` / `LOW_AVAILABLE`（非 DRY_RUN） | `MARGIN_LIMIT` |
| 20 | 强平等级 `WARN`/`CRITICAL`/`FLATTEN`（非 DRY_RUN） | `LIQ_LIMIT` |
| 21 | **开仓前强平距离预检**（详见 §8.3） | `LIQ_PRICE_UNKNOWN` / `LIQ_TOO_CLOSE` / `STOP_BEYOND_LIQ` |
| 22 | AI 熔断 / 预算耗尽 | `AI_BUDGET_EXHAUSTED` |
| 23 | 仓位反算后不足最小量 / 总名义超 `max_total_notional_pct` / 单笔超 `max_position_notional_pct` / 低于 `min_notional_usdt` | `EXPOSURE_EXCEEDED` / `PRICE_INVALID` |

### 7.3 仓位反算

```
risk_budget = 权益 × risk_per_trade_pct
raw_qty     = risk_budget / (|入场价 − 止损价| × 合约乘数)
qty         = floor(raw_qty / qty_step) × qty_step
名义价值    = qty × 入场价 × 合约乘数
超 权益 × max_exposure_multiple → 按上限缩量；超 max_position_notional_pct → 拒绝
```

权益口径：**钱包余额 + 未实现盈亏**（不是可用余额，避免占用保证金被误当亏损）。止损/止盈价：`入场 ∓ sl_mult×ATR`、`入场 ± tp_mult×ATR`，倍数取策略参数，开启 AI 时取 AI 夹紧后的值。

### 7.4 风控红线的执行范围

- ✅ 日亏/连亏熔断依赖已实现盈亏（由 `position_closer.finalize_close` 统一写入，见 §11）。
- ✅ "今日"边界按 `trading_day_timezone`（默认 Asia/Shanghai）切日。
- ✅ `POST /api/trading/reset-drawdown` 以当前权益重置回撤峰值。

---

## 8. 强平防护模块（v1.0.9）

目的：防止爆仓。三层——**开仓前预检**、**持仓中监控与分级处置**、**监控自身故障的失败安全**。核心代码 `core/liq_guard.py`，设计与实测见 `Gate-v1.0.9-防爆仓专项.md`。

### 8.1 距强平价与等级

- 距离定义：`room = |标记价 − 强平价| / 标记价`。
- 等级阈值（可配）：

| 等级 | 默认条件 | 系统动作 |
| --- | --- | --- |
| `NORMAL` | room > 10% | 无 |
| `WATCH` | ≤ 10% (`liq_watch_distance_pct`) | 提示 |
| `WARN` | ≤ 5% (`liq_warn_distance_pct`) | **禁止新开仓**（`LIQ_LIMIT`）+ 告警 |
| `CRITICAL` | ≤ 3% (`liq_critical_distance_pct`) | 自动降仓（需 `margin_auto_reduce`）|
| `FLATTEN` | ≤ 1.5% (`liq_flatten_distance_pct`) | 全平（需 `margin_auto_reduce`） |

- ✅ 强平价优先取交易所持仓 `liq_price`；缺失时 ✅ 发 `LIQ_PRICE_UNKNOWN` 告警并按失败安全处理。

### 8.2 强平价模型

| 能力 | 状态 | 说明 |
| --- | --- | --- |
| 逐仓强平价（预估） | ✅🧪 | `liq = E(1∓1/L)/(1∓r)`；开仓前预检用 `r = liq_maintenance_rate_assumed`(默认 0.5%，保守) |
| 持仓中强平价 | ✅🧪 | 优先取交易所持仓返回的 `liq_price`，不自行重算 |
| 全仓强平价（用于降仓规划） | ✅🧪 | `equity_X = total + Σ全仓upl − Σ(其它全仓mm) − Σ逐仓保证金`（混合账户修正已 Testnet 验证） |
| `Q_max`（可承受数量） | ✅ | 给定目标距离反推最大持仓量 |
| 维持保证金率档位 | ⚠️ | 设计文档记录了 BTC tier1 0.4%（≤1,000,000 USDT）、ETH tier1（≤200,000）与 +0.075% 费用项，代码未内置档位表，统一用假设费率（偏保守） |
| 跨档 `Q_max` 在大仓位下的验证 | ❌ | 需大额账户，未验证 |

### 8.3 开仓前预检（RiskGuard #21）

- ✅ 按目标杠杆估算逐仓开仓后的强平价与距离：`need = max(min_liq_distance_pct, 止损距离% / stop_to_liq_ratio_max)`。
- ✅ **自动降杠杆**（`liq_auto_lower_leverage`，默认开）：杠杆过高则降到 `floor(max_leverage_for_room)`，`RiskDecision.leverage` 返回有效杠杆，编排器用它设置杠杆、写保护 JSON 与 `Position.leverage`；审计细节记 `leverage_lowered_to/leverage_requested`；降到 1× 仍不满足则拒绝。
- ✅ 拒绝码：`LIQ_TOO_CLOSE`（强平太近）、`STOP_BEYOND_LIQ`（止损在强平价之外）、`LIQ_PRICE_UNKNOWN`。
- ✅ 开仓一律 `set_leverage` 只带 leverage ⇒ 交易所为**逐仓**（`pos_margin_mode="isolated"`），预估在 Testnet 比交易所真值保守约 0.075–0.083%。

### 8.4 持仓中监控与自动降仓

| 能力 | 状态 | 说明 |
| --- | --- | --- |
| 独立监控循环 | ✅🧪 | `_liq_tick` 每 `liq_monitor_interval_sec` 秒评估，结果写 `bus.liq_positions` 与 `bus.liq_level` |
| 自动处理开关 | ✅ | `margin_auto_reduce`（默认 **开**，v1.0.10 起）：关闭时仅告警 `LIQ_ACTION_PENDING`；关闭状态每进程告警一次 `LIQ_AUTO_REDUCE_OFF`，并写入 `bus.margin_auto_reduce`（顶栏显示「自动处置: 开/关」） |
| 降仓计划 | ✅ | `plan_cut` 选择目标仓位与数量，使降后 room 回到 `liq_target_distance_pct`(6%)；单步最多削减 `margin_reduce_ratio`(50%)；剩余不足最小量则全平 |
| 冷却 | ✅ | `liq_reduce_cooldown_sec`(30s) |
| 本地台账偏差 | ✅🧪 | 交易所仓位与本地记录不一致 `LIQ_LOCAL_DRIFT`：以交易所为准夹紧数量 |
| 无本地记录仓位 | ✅🧪 | `EXCHANGE_DIRECT`：直接向交易所 reduce-only 下单（`t-lqx-` 订单号），随后由对账 `QTY_SYNC` 校正本地数量 |
| 事件 | ✅ | `MARGIN_AUTO_REDUCE`（降仓执行）、`LIQ_PRICE_UNKNOWN`、`LIQ_ACTION_PENDING`、`LIQ_LOCAL_DRIFT` |
| 部分成交 | ✅ | 按实际成交量记账 |
| 失败安全 | ✅ | 监控连续失败 3 次 → P0 `MARGIN_MONITOR_ERROR` 并将 `liq_level` 置 `WARN`（阻止开仓） |

### 8.5 账户保证金率监控（对账周期内）

- ✅ 权益/维持保证金 < `margin_ratio_reduce`(1.5) → `REDUCE`；< `margin_ratio_warn`(3.0) → `WARN`；可用/权益 < `min_margin_ratio`(0.2) → `LOW_AVAILABLE`。
- ✅ `REDUCE`/`LOW_AVAILABLE` 时 P0 并禁止新开仓（`MARGIN_LIMIT`）。
- ✅ 账户保证金率只做告警/禁开；**减仓与全平由 §8.4 的逐仓位强平距离驱动**。

### 8.6 前端可见性

- ✅ 总览持仓表新增「强平价 / 距离」列；顶栏标签「距强平 …」；系统设置新增「强平距离防护」卡片（全部 `liq_*` / `min_liq_distance_pct` / `stop_to_liq_ratio_max` / `liq_maintenance_rate_assumed` / `liq_auto_lower_leverage` / `margin_auto_reduce` 开关）。
- `GET /api/trading/overview` 的持仓项包含 `liq` 字段。

### 8.7 已验证与未验证

- 🧪 Testnet：预检估算（A–D 场景 26/26）、混合全仓+逐仓、无本地记录直接降仓（场景 E：869→453，room 6.01%）、本地+直接降仓混合（场景 F：local 214 + direct 199，room 5.91%）。
- ❌ 未验证：大额账户跨档 `Q_max`；long 5× 预检组合；平逐仓腿对全仓腿强平价的影响；WS 驱动监控（决定 REST 轮询足够）。

---

## 9. 下单与保护链路（TradingOrchestrator）

### 9.1 单个信号的完整处理

```
取策略 → 指标 → 信号 NONE? → 审计 NO_SIGNAL
→ [(可选)反向信号平仓]
→ Testnet/Live 自动开仓预检：已有持仓或在途订单时跳过 AI
→ [AI 预算 → 节流 → 并发 → 资金费率 → AI 判定]
→ Testnet/Live 且 mock_market? → TRADE_REJECTED_MOCK_MARKET
→ AI 拒绝? → AI_REJECTED
→ 算止损止盈 → 合约元数据(持仓模式/乘数/步长) → dual_plus? → POSITION_MODE_UNSUPPORTED
→ RiskGuard.evaluate_open(含强平预检/自动降杠杆) → 拒绝 → RISK_REJECTED
→ MANUAL_TEST? → 仅分析
→ 设置杠杆(有效杠杆) → 意图落库 OrderIntent(PENDING→SENT)  ← 先写后发
→ TradeOrder(SUBMITTING) → 注册临时本地硬止损 + 启动"无保护窗口"看门狗
→ GateClient.place_order(LIMIT/GTC) → 结果处理 → 审计 ORDER_PLACED
```

- ✅ 每 symbol 串行（`symbol_locks`）；所有分支写 `audit_logs`；编排器内部异常落审计 `ORCH_ERROR:<类型>`。
- ✅ 自动策略的 `SYMBOL_OCCUPIED` 按策略版本、币种、方向、K 线和持仓 ID 合并。首条保留指标，后续更新 `indicators_snapshot.repeat_count`（不含首次）和 `last_received_ms`（Unix 毫秒）。重启后重新分组；每次仍查实时持仓，手动试运行、反向平仓与下单前复核不受影响。
- ✅ `_handle_event` 负责 STOP 分流、信号和风控检查、意图落库；`_apply_ai_filter` 负责 AI 研判。`_execute_entry` 获得对账锁后复核执行模式、急停等开关，`_submit_entry` 发单，`_settle_entry` 合并响应与已收到的私有 WS 状态。

### 9.2 订单形态

| 项 | 实况 |
| --- | --- |
| 开仓单 | **仅限价 LIMIT / GTC**，价格取最新收盘价 |
| 市价单 | 仅用于：本地止损/止盈、手动平仓、无保护超时平仓、NewsIntel 减仓、强平降仓（均 reduce-only IOC） |
| 持仓模式 | 仅单向 `single`；`dual_plus` 被拒 |
| 订单号前缀 | `t-gat-`(开仓) `t-fst-`(本地止损) `t-ftp-`(本地止盈) `t-rv-`(反向平仓) `t-man-`(手动平仓) `t-up-`(无保护超时) `t-rsl-`(补挂止损) `t-lq…`(强平降仓；无本地记录的直接降仓为 `t-lqx-`) |

### 9.3 保护单

- ✅🧪 开仓成功后立即挂两张条件单（reduce-only、`auto_size=close_long/close_short`、`price_type` 取策略配置）：止损（LONG rule=2 / SHORT rule=1）、止盈。
- ✅ 止损单挂失败 → 立即 reduce-only 市价平仓，返回 `PROTECTION_FAILED`；止盈单失败只发 P1 `TP_ORDER_FAILED`，由本地止盈兜底。
- ✅ 条件单 `trigger.expiration` 钳制 ≥86400s；触发价需在现价"未满足"一侧（否则被交易所拒，走"立即平仓"安全路径）。
- ✅ 止损/止盈条件单 id 分别入库（`Position.protection_order_id` / `take_profit_order_id`），并写入 `TradeOrder.protection_json`（含杠杆），供对账接管复用。

### 9.4 无保护窗口看门狗与临时止损

- ✅ 提交即计时 `max_unprotected_ms`（默认 3000，界面 500–3000）；到期仍无保护单 → P0 `UNPROTECTED_TIMEOUT` + 市价 reduce-only 平仓；平仓失败置 `RECONCILIATION_REQUIRED`。
- ✅ 下单前即以止损价注册 `bus.hard_stops`（临时），成交后用真实 `position_id` 替换。

### 9.5 成交结果处理

| 结果 | 处理 |
| --- | --- |
| 即时成交（或 DRY_RUN） | 订单 `FILLED` + `Position(OPEN)` + `PositionStop(ACTIVE)` + 硬止损 + 立即对账；仅 `DRY_RUN` 写模拟 `TradeFill` |
| 挂单未成交 | 订单 `ACKNOWLEDGED`，启动超时撤单（`open_limit_timeout_seconds` 默认 15s）；不建 Position；迟到成交由对账接管（§12） |
| 失败/拒绝 | 订单 `REJECTED`/`UNKNOWN`，意图 `FAILED`/`UNKNOWN`，移除临时止损；`UNKNOWN` 意图阻断后续开仓 |

- 订单状态：`CREATED / SUBMITTING / ACKNOWLEDGED / PARTIALLY_FILLED / FILLED / CANCELED(CANCELLED) / REJECTED / UNKNOWN`（⚠️ 拼写 `CANCELED`/`CANCELLED` 并存，G-15）。
- 意图状态：`PENDING → SENT → ACKED → FILLED`；异常 `FAILED / UNKNOWN / CANCELED`。
- 超时撤限价单有两处：开仓任务自带 + 周期对账扫描。

---

## 10. 本地止损 / 止盈监控（StopMonitor）

- ✅ **双通道**：通道 A = 总线 WS 标记价/最新价；通道 B = 每 1s 独立轮询（DRY_RUN/mock 用总线价代替；非 mock 时优先用本地最新价，仅在缺失时才查交易所持仓 `mark_price`，避免每 tick 一次请求）；取**最保守价**（LONG 取最小、SHORT 取最大；止盈需所有价源一致）。
- ✅ 触发后置 `one_shot` 并发 `STOP` 事件（去重键含 position_id/止损价/版本），由编排器 `_handle_fast_stop` 处理：持仓置 `CLOSING` → reduce-only 市价 IOC → 成功 `CLOSED`；失败 `RECONCILIATION_REQUIRED`；审计 `LOCAL_STOP_TRIGGERED`/`LOCAL_TP_TRIGGERED`。
- ✅ 每持仓平仓 `close_intent_locks` 互斥，防与手动平仓冲突。
- ✅ 行情过期只禁开仓，不影响止损监控。
- ✅ DRY_RUN 下止盈/止损同样被模拟触发。

---

## 11. 平仓、盈亏结算与残留清理（`position_closer`）

| 能力 | 状态 | 说明 |
| --- | --- | --- |
| `close_position_market` | ✅ | 统一市价 reduce-only 平仓；渠道：`LOCAL_STOP / LOCAL_TP / MANUAL_CLOSE / SIGNAL_EXIT / UNPROTECTED_TIMEOUT / NEWS_INTEL / EXCHANGE_PROTECTION / KILL_SWITCH / MARGIN_REDUCE`（另有 `AUTO_FLATTEN` 订单通道） |
| `reduce_position_market` | ✅ | 部分减仓（NewsIntel reduce、强平降仓复用） |
| 市价全平入账 | ✅ | 发单前提交平仓意图、订单及 `CLOSING` 状态，网络请求期间不占用 SQLite 写锁。对账跳过正在平仓的仓位。通过成交编号去重，先到的手续费随平仓结算，迟到的手续费按平仓订单号更新订单、仓位和策略；交易所净盈亏不重复扣费。 |
| `finalize_close` | ✅ | 统一计算并写入已实现盈亏（`TradeOrder/Position/Strategy`）：价差×数量×合约乘数 − 平仓手续费 − 开仓手续费按比例 + 资金费净额（全平时汇总，失败按 0）；全平且盈利 `win_trades += 1`；DRY_RUN 同步模拟权益 |
| 交易所侧平仓 | ✅🧪 | 直接用 `position_close.pnl` |
| 残留条件单撤销 | ✅🧪 | 平仓后撤交易所残留止损/止盈（触发的那张除外）；失败 P1 `RESIDUAL_PROTECTION_ORDER` |
| 平仓滑点监控 | ✅ | 成交价偏离触发参考价 > `max_slippage_pct` → P1 `SLIPPAGE_EXCEEDED`（不阻止平仓） |
| 手动平仓 | ✅ | `POST /api/trading/positions/{id}/close`，前端总览"市价平仓" |

---

## 12. 对账与私有 WS 入账

### 12.1 对账触发

| 触发 | 来源 |
| --- | --- |
| `BOOT` | 启动阶段，未通过不 READY |
| `EVENT` | 私有 WS 回调（同 symbol 1s 去抖）、成交后立即 |
| `PERIODIC` | 默认 60s（30–300s 可配）；私有 WS `DEGRADED` 时缩短至 5s |

### 12.2 对账内容（非 DRY_RUN）

开仓发单至保护单信息提交期间，事件和周期对账等待同一把进程内锁，释放后再读取交易所快照。对账任务内的告警在事务成功提交并释放锁后发送，避免另开 SQLite 写事务等待自身。

1. ✅ **意图**：非终态意图匹配交易所挂单 → `ACKED`；不匹配且已发送 → `UNKNOWN`（阻断开仓）。
2. ✅🧪 **本地有仓、交易所无仓**：先查条件单状态与 `position_close` 历史；能解释（止盈/止损/强平/ADL）则置 `CLOSED`、回写 PnL、撤另一张条件单，强平/ADL 发 P0；无法解释才记漂移、置 `RECONCILIATION_REQUIRED`、策略置 PAUSED、P0 `RECONCILE_DRIFT`。
3. ✅ **数量不一致（`QTY_SYNC`）**：以交易所为准修正本地数量，`stop_version+1`（直接降仓后依赖此项校正）。
4. ✅ **有仓无保护单**：自动补挂止损（`MISSING_STOP` P0）；补挂失败 → `RECONCILIATION_REQUIRED`。
5. ✅ **迟到成交接管**：交易所有仓本地无记录时，匹配最近 24h 系统开仓订单，建 `Position`+`PositionStop`+本地止损，复用订单条件单 id（失效则补挂），订单/意图置 `FILLED`，P1 `ORPHAN_ADOPTED`；匹配不到 → P0 `ORPHAN_POSITION`。
6. ✅ **`auto_flatten_on_drift`**（默认关）：对无法匹配的孤儿仓位市价 reduce-only 平仓。
7. ✅ 同步 `hard_stops` 与 `PositionStop`；同步账户权益（钱包+未实现）与保证金状态。
8. ✅ 结果写 `reconciliation_runs`；`drift==0` 且无未知意图才 `ok=true`。
- DRY_RUN：恒 ok，仅同步本地止损。

### 12.3 私有 WS（`private_feed` + `fill_ingest`）

- ✅🧪 订阅 `futures.orders / usertrades / positions`（测试网新地址）；DRY_RUN/mock 关闭；无 Key 显示 `NO_CREDENTIALS`；断线 P1 并重连。
- ✅ `orders` → 更新订单状态/成交量/均价/意图（交易所 `finished` 为权威，可纠正本地误标）。
- ✅ `usertrades` → 按 `gt-{id}` 去重写 `trade_fills`，累加手续费；系统平仓单手续费从已记 PnL 扣除。REST 返回的是订单累计量，不重复写成逐笔成交。迟到的部分成交不降低已确认的累计量；若私有 WS 缺失，订单可已成交但没有对应逐笔明细。
- ✅ 非系统订单（`text` 非 `t-`）忽略；入账与对账并行触发。
- ⚠️ 强平降仓（`t-lqx-`）成交经 `fill_ingest` 的处理尚未单独核对。

---

## 13. Gate 客户端（GateClient）

| 能力 | 状态 | 说明 |
| --- | --- | --- |
| 签名 | ✅🧪 | Gate APIv4 HMAC-SHA512（`gate_auth.py`） |
| 环境地址 | ✅🧪 | Testnet REST `https://api-testnet.gateapi.io/api/v4`；WS `wss://ws-testnet.gate.com/v4/ws/futures/usdt`；旧地址自动迁移 |
| 写队列 | ✅ | 优先级队列单 worker 串行；保护/平仓优先（`protective_order_priority`） |
| 限速 | ✅ | 下单最小间隔（默认 20ms）、撤单（默认 10ms） |
| 429 退避 | ✅ | 指数退避（基准 200ms，最多 3 次），近 60s 429 次数入总线 |
| 价格/数量预校验 | ✅ | 数量>0、价格有限、偏离标记价限制、名义≥`min_notional_usdt`（reduce-only 豁免） |
| 价格类型映射 | ✅ | LAST/MARK/INDEX → Gate 枚举，失败即抛错 |
| 读接口 | ✅🧪 | 账户（`total/available/unrealised_pnl/maintenance_margin/position_margin`）、持仓（含 `liq_price`/保证金/杠杆）、挂单、资金费率（缓存）、合约元数据、条件单状态、`position_close`、`account_book`、`my_trades` |
| 写接口 | ✅🧪 | 设杠杆（仅 leverage ⇒ 逐仓）、下单、条件单（`auto_size`）、市价平仓、撤单、撤条件单 |
| DRY_RUN | ✅ | 本地模拟成交/平仓/撤单 |
| 防呆 | ✅ | Testnet/Live 且 `mock_market=true` 的任何写入被拒 |
| 健康检查 | ✅ | 时钟 → 公共合约 → 签名读合约账户 → `VERIFIED`；权限自检提示（关提现/绑 IP） |
| 功能禁用 | ✅ | 禁用项抛 `FeatureDisabledError` |
| 范围 | ⚠️ | 仅 `/futures/usdt/*`，无现货 |
| 字段核对 | ✅ | `python -m scripts.verify_gate_fields --mode LIVE|TESTNET`（只读） |
| 出站网络 | ✅ | 所有 httpx 调用强制 `trust_env=False`：系统代理或畸形 `NO_PROXY`（如 `[::1]`）不得接管/打断交易链路 |
| 写 worker 生命周期 | ✅ | `ensure_worker()` 检查 `_worker_task` 是否 `done()` 后重建（不用布尔标志，避免换事件循环后请求永久挂起）；`stop_worker()` 在 shutdown 与测试收尾中调用 |

**条件单 `auto_size` 核对**：`GET /api/trading/auto-size-checklist`（6 项清单）、`POST /api/trading/auto-size-probe`（payload 预览；TESTNET 下可真实探测；LIVE 一律拒绝）。⚠️ 核对状态不持久化、不作为 LIVE 放行门槛（G-16）。

---

## 14. 时间同步（TimeSync）

- ✅ 以 Gate 服务器时间计算偏移 `offset_ms = 本地 − 服务器`，每小时由 watchdog 触发刷新。
- ✅ 校时请求同样 `trust_env=False`（代理会引入额外延迟，甚至因 `NO_PROXY` 解析失败直接报错，使偏移检测静默失效）。
- ✅ 三级：`NORMAL`(<5s) / `MONOTONIC`(5–30s) / `CRITICAL`(>30s)。
- ✅ `MONOTONIC` 档用"最近校准点 + 单调时钟"推算，防墙钟跳变影响 NewsIntel；P2 告警。
- ✅ `CRITICAL`：非 DRY_RUN 启动退出；运行中 NewsIntel 发 P0。
- ✅ `TimeSync.now()` 返回交易所对齐的 naive UTC，NewsIntel 全部窗口判断使用。

---

## 15. 消息面模块（NewsIntel）

**定位**：只提供"环境态与防守约束"，**从不生成开仓方向**，也**不影响平仓/止损**（风控开仓路径单向读取）。

```
CalendarSync(模板/CSV/手动) ─┐
快讯入口(手动推入/Webhook) ──┼→ EventWindowManager → 约束合并 → bus.news_intel → RiskGuard(开仓)
确认数据(ETF 流向) ───────┘        └→ 撤单 / reduce / tighten / 告警 / 审计
Runtime：tick 5s、lease 续约、数据可信度、每日归档、watchdog 自愈
```

### 15.1 事件日历

| 来源 | 说明 |
| --- | --- |
| 内置模板 | ✅ FOMC 走官方日历、CPI/NFP 等走 ForexFactory 周历（v1.3）；`templates.py` 的 3 条近似占位降级为兜底（`reference_only`，不建窗） |
| CSV 导入 | ✅ `POST /api/news/calendar/import`；必填 `timezone`(IANA)；缺列/非法时区/缺标题或时间 → **整批拒绝**并返回行号原因；统一转 UTC；按 (source, external_id) upsert |
| 手动创建 | ✅ `POST /api/news/events`（A/B/C、scope、symbols、分类）；⚠️ 时区固定 `UTC`（G-20） |
| 查询 | ✅ `GET /api/news/calendar?days=&severity=`（默认 14 天，最多 60）；`week-summary` 未来 7 天 A/B |

分类 `FED / MACRO_DATA / GEO_ENERGY / GOLD_FLOW / CRYPTO_NATIVE / TECH_SWAN`；Scope `ALL / SYMBOL / SYMBOL_SET`。

### 15.2 事件窗口（A/B 级）

- 边界：普通事件 `[scheduled − 30m, scheduled + 60m]`；FED 且有 `decision_at`：`[decision − before, (press_at 或 decision) + after]`。
- 状态机：`SCHEDULED → IN_WINDOW → CLOSED`；COOLDOWN：`COOLDOWN → CLOSED`。

| 规则 | A 级窗 | B 级窗 | COOLDOWN-A | COOLDOWN-B |
| --- | --- | --- | --- | --- |
| 禁止新开仓 | ✅ | ❌ | ✅ | ❌ |
| 杠杆上限 | — | `b_max_leverage`(3) | — | 同 B |
| 撤系统开仓单 | ✅ | ❌ | ✅ | 可配 `cooldown_b_cancel` |
| 存量仓动作 | `position_action`(none/reduce/tighten) | none | none | none |

增强：✅ 提前提醒（30/15/5 分钟 P1）、时间修订检测、窗口合并（间隔 ≤`merge_gap_min`）、波动率延长出窗（默认关）、人工解除（`POST /api/news/windows/{id}/release`，必填原因，解除后 30s 不重进）、每日 03:00 归档。

### 15.3 快讯与 COOLDOWN

- 入口：✅ 本机手动推入 `POST /api/news/feed/manual`；✅ 外部 Webhook `POST /api/news/webhook/ingest`。
- 关键词分类（规则式，仅识别 BTC/ETH/SOL）：被盗/hack → A(high)；hack+否认词 → C；脱锚/depeg → A；SEC+批准 → C；SEC+驳回/起诉/罚款 → A；量子/quantum → A(medium)；其它 → C。
- COOLDOWN：A=30m / B=15m；置信度 < medium 只入库待复核；同词 24h 内 ≥3 次命中 → 抑制并入复核队列；写审计 `NEWS_COOLDOWN_ENTER`。
- ⚠️ 复核队列 `false_positive` 标记不反向影响分类（G-10）。

### 15.4 约束合并、订单归属与存量仓动作

- ✅ 多窗口合并：`block/cancel/slippage` 取 OR，`max_leverage` 取最小，`position_action` 取最严，lease 取最早过期；⚠️ 全局一份约束，symbols 取并集（偏保守）。
- ✅ 订单归属分类：`SYSTEM_ENTRY`（撤，最多重试 3 次，失败 P0 `UNPROTECTED_ORDERS`）/ `SYSTEM_PROTECT`（保留）/ `FOREIGN`（默认只告警）/ `UNKNOWN`（不撤，补本地硬止损接管 2 小时 + P0）。
- ✅ **reduce**（仅 A 窗，默认 `none`）：目标量幂等，reduce-only 市价，进度表 `ni_reduce_progress`，超 `reduce_retry_max` → `REDUCE_STUCK` P0；部分成交按实际成交量记账。
- ✅ **tighten**：只收紧不放松，目标止损 1.0×ATR(5m,14)；先本地接管 → 撤旧保护单 → 挂新保护单；3s 未确认回滚 + P0；回滚失败 → `RECONCILIATION_REQUIRED`。

### 15.5 lease、恢复与自愈

- ✅ lease（TTL 120s，心跳 30s）；启动先写 lease 再 Ready；过期 → 保持最后约束 + P0，不静默放行。
- ✅ 启动恢复：重放进窗处置；恢复失败 → 强制 `IN_WINDOW + scope=ALL` 禁开（`NEWS_RECOVERY_FAIL_CLOSED`），直到人工 release；`enforce_risk=false` 也不豁免该锁。
- ✅ Runtime watchdog：任务退出/60s 无 tick → 后台重启；10 分钟未恢复 → P0。
- ✅ `data_trust`：`OK / STALE(<6h,P1) / UNAVAILABLE(≥6h,P0)`；`fail_closed=true` 且 UNAVAILABLE 且无窗口 → 禁开。真实日历源：FOMC（federalreserve.gov，`fomc_calendar`）+ 宏观发布（ForexFactory 周历，`economic_calendar`，v1.3）；宏观源连续 `stale_after_hours` 未成功拉取会把 trust 夹到 STALE（`ni-trust-ff-stale`）。

### 15.6 安全与确认数据

- ✅ 手动推入：本机 Token（`X-NewsIntel-Local-Token`，可轮换）+ Origin 须 127.0.0.1/localhost + 10 次/分限流。
- ✅ Webhook：HMAC-SHA256（`timestamp.nonce.body`）、±300s、nonce 10 分钟防重放、body ≤64KB、60 次/分限流、常量时间比较、密钥可轮换；⚠️ 未配置密钥时允许无签名推送。
- ✅ ETF 净流入（Farside 尽力而为解析，EOD，仅告警，不参与决策）。每 15 分钟轮询，源连续失败 3 次 `UNAVAILABLE`。
- ✅ 外部数据源全部 `trust_env=False`：系统代理或畸形 `NO_PROXY`（如 `[::1]`）曾让所有源静默拿不到数据。
- ✅ 宏观发布日历：ForexFactory 周历 JSON（`adapters/economic_calendar.py`），只取 USD + High/Medium + 发布家族白名单，见 `docs/NewsIntel-v1.3.md`。
- ✅ crypto 快讯：Cointelegraph RSS（`adapters/crypto_rss.py`）每 `crypto_poll_sec`(180s) 拉取 → 复用 `classify_headline` → 默认写 `ni_news_items` 并置 `review_status=pending`（P2 提醒），**不自动开窗**；要自动处置需显式开 `crypto_rss_auto_window`（实测整批 9/30 条被判 A，其中 8 条是 quantum 主题）。
- ✅ 数据源开关已进设置抽屉（消息情报设置 → 宏观发布日历 / crypto 快讯 / 轮询间隔 / 最大时效 / 自动进窗），`crypto_rss_auto_window` 打开需输入 `CONFIRM AUTO-WINDOW` 二次确认（与 `enforce_risk` 同款）。
- ✅ FedWatch 探针已移除：CME 的 Akamai 边缘按**出口 IP** 封禁爬虫（响应体写明 "This IP address is blocked due to suspected web scraping activity"，换 UA 同样 403），且该探针每 15 分钟请求一次却从不产出概率，等于自己把 IP 送上名单。要 FedWatch 数据请走 CME DataMine / 付费 API 或人工录入。

### 15.7 NewsIntel 设置（`PUT /api/news/settings`）

`enabled, enforce_risk, fail_closed, position_action, reduce_ratio, cancel_open_orders, pre_alerts_min, a_window_before/after_min, b_max_leverage, cooldown_min_a/b, vol_release_enabled/multiple, window_extend_min, window_max_extensions, merge_gap_min, webhook_secret/max_bytes/rate_per_min, manual_rate_per_min, reduce_retry_max, foreign_order_policy, cooldown_b_cancel, cooldown_suppress_hits, window_archive_hour`。`enforce_risk=false`（仅告警）前端须输入 `CONFIRM NO-GUARD`。

> 💤 `slippage_guard_before/after_sec` 未参与计算；A 窗 `slippage_guard` 标志因开仓恒为限价且 A 窗禁开而无增量作用。
> 因此这两个键**不开放写**（`SettingsIn` 不收、测试里列在 `READ_ONLY_BY_DESIGN`），避免把一个没有读取方的参数暴露成“可调”。

---

## 16. 回测模块

独立离线研究：[BTC / ETH 突破与动量验证](./Trend-study.md)，使用公开归档与历史资金费，不接入交易执行。

策略实验室 `/lab`：A–F 为 BTC 测试网影子账户；H60 为 BTC、ETH 正式行情独立前向模拟，每 4 小时自动生成收益和风险报告，均不下单。见 [H60 运行与恢复](./Trend-study.md#h60-独立前向模拟)。

入口 `POST /api/strategies/{id}/backtest`。

| 项 | 实况 |
| --- | --- |
| 信号引擎 | ✅ 与实盘共用 `evaluate_strategy` |
| 数据 | 请求 K 线 → 总线内存 K 线 → 不足 50 根用确定性合成行情兜底（⚠️） |
| 成本模型 | 手续费 4bps、滑点 2bps（可调）；成本压力 = 手续费×1.5 |
| 仓位 | 单笔风险占比 / 止损距离反算；同时最多 1 个持仓 |
| 出场 | 止损/止盈（按收盘价判断）；反向信号出场受 `exit_on_reverse_signal` 控制（与实盘口径一致） |
| 评估分段 | 70/30 训练/测试；3 折滚动；成本压力 |
| 指标 | 交易数、胜率、PF、期望、最大回撤、Sharpe、Calmar、已实现盈亏 |
| 上线门槛 | 测试集 PF>1.2 ∧ 回撤<20% ∧ 交易数≥30 ∧ 成本压力后仍盈利 |
| 落库 | `strategy_metrics`（`BACKTEST`） |
| 事件窗对比 | ✅ `news_window_filter=off|exclude|only` 或 `news_compare=true`；回放中门控新开仓；判定 `PASS/FAIL/INCONCLUSIVE`，样本不足 `confidence=LOW`；另落 `BT_NEWS_EXCL` / `BT_NEWS_ONLY` |

⚠️ 回测按收盘价成交，实盘为限价单；回测不模拟强平。

---

## 17. 告警与通知

- ✅ 统一入口 `notifier.emit`：去重（`dedupe_key`，默认静默 300s）→ 落库 `alerts` → Windows Toast（PowerShell）→ 可选 Webhook（POST JSON，成功标 `delivered`）。
- ✅ 每日 08:00 日报（权益、当日 PnL、持仓数、拒单数、告警数；"当日"按交易日时区）。
- 分级：P0（立即处理）/ P1 / P2。
- 主要事件：`BOOT_RECONCILE_FAIL` `RECONCILE_DRIFT` `ORPHAN_POSITION` `ORPHAN_ADOPTED` `MISSING_STOP` `UNPROTECTED_TIMEOUT` `TP_ORDER_FAILED` `RESIDUAL_PROTECTION_ORDER` `SLIPPAGE_EXCEEDED` `WS_DISCONNECT` `PRIVATE_WS_DOWN` `AI_CIRCUIT` `MARGIN_AUTO_REDUCE` `MARGIN_MONITOR_ERROR` `LIQ_PRICE_UNKNOWN` `LIQ_ACTION_PENDING` `LIQ_LOCAL_DRIFT` `window.enter/exit/extended` `calendar.pre_alert` `news.high_severity` `news_intel.*` `trust.degraded` `lease.expired` `etf.flow_alert` `UNPROTECTED_ORDERS` `WINDOW_RECOVERY_FAILED` `DAILY_REPORT`。
- ⚠️ Toast 仅剔除引号后拼入 PowerShell 脚本（G-19）。
- ✅ Webhook 推送同样 `trust_env=False`：代理配置不当会让告警静默失败，比报"不可达"更危险。

---

## 18. 可观测性与运维

| 接口 | 内容 |
| --- | --- |
| `GET /health/live` | 存活 + 刷新 watchdog 心跳 |
| `GET /health/ready` | 就绪总览 |
| `GET /api/stream` | SSE 实时快照：`snapshot` 事件携带 `{overview, ready}`；内存签名变化时立即推、至少每 5s 一帧、20s 心跳；交易所权益缓存 15s |
| `GET /api/metrics/positions` | 活跃持仓、止损版本、保护单 id |
| `GET /api/metrics/latency` | 行情延迟、通道心跳、时钟偏移 |
| `GET /api/metrics/ai` | 供应商/模型/用量/熔断/失败 |
| `GET /api/metrics/reconcile` | 最近 20 次对账 |
| `GET /api/metrics/risk-rejects` | 当日风控拒绝按原因聚合 |
| `GET /api/metrics/news-intel` | `blocks_total, cancels_total, cancel_latency_ms, cancel_fail_total, unknown_order_ratio, foreign_order_total, takeover_total, reduce_stuck_total, tighten_rollback_total, runtime_restart_total, lease_expired_total, recovery_fail_total, blocked_manual_open_total, window_duration_total, cooldown_total, source_failures, clock_tier` |
| `GET /api/metrics/strategy/{id}` | 策略汇总 + 最近 10 条回测指标 |

- ✅ `build_overview()` / `build_ready()` 统一由 `app/core/snapshot.py` 提供，`/api/trading/overview`、`/health/ready` 与 `/api/stream` 共用——改字段只改一处。
- ✅ `overview.recent_decisions`：最近 20 条 `audit_logs` 摘要（`final_action`、`risk_reason`、`ai_reasoning` 截断 200 字、epoch `ts`），随快照一起推、不新增接口也不新增轮询；仅供事件流显示「信号后来怎么了」，是只读展示字段。
- ✅ 仪表盘不再双重轮询：原先 App 壳层 + 总览页各 5s 拉一次 overview（Testnet/Live 下每次都带一次签名 `GET /futures/usdt/accounts`），现在由壳层持有单条 SSE 订阅，经 `SnapshotContext` 分发给各页面。

运维：`start-all.ps1` / `stop-all.ps1`（默认后台，日志在 `.run\logs\`）、单独调试用 `start-backend.ps1` / `start-gold-backend.ps1` / `start-frontend.ps1`、`watchdog.ps1`；灾难演练（杀进程重启核对对账与止损恢复、断行情 WS 观察降级、急停后重启仍生效）。

数据库运维：

- 迁移：`python -m alembic revision --autogenerate -m "..."` → 检查 → `upgrade head`；`alembic check` 校验模型与库是否漂移。
- 重置交易历史：`python -m scripts.reset_trading_data`（默认干跑，`--yes` 才删，自动备份到 `data/backups/`，可用 `--keep-news`），保留 API Key / 执行模式 / 阈值 / 策略定义 / 新闻日历。
- ⚠️ **备份不要复制 `.db` 文件**：WAL 模式下新数据还在 `-wal` 里，必须用 `sqlite3` 的 `backup()`（脚本已如此）；且 `backend/data/` 内含明文密钥。

---

## 19. REST API 清单

统一返回 `ApiResponse{request_id, ok, error_code, message, data}`。

**交易 `/api/trading`**：`GET overview`（含持仓 `liq`、`recent_decisions` 最近 20 条决策摘要）· `GET klines`（`with_markers=true` 附带成交标记；按当前 `execution_mode` 过滤、跳过无价成交）· `GET positions`（仓位历史，分页 + `status` 筛选，含 `close_reason`/`realized_pnl`）· `GET orders`（分页+多条件筛选）· `GET reconcile-runs` · `GET alerts` · `GET audit-logs` · `POST positions/{id}/close` · `POST kill-switch` · `POST reset-drawdown` · `GET auto-size-checklist` · `POST auto-size-probe`

**策略 `/api/strategies`**：`GET ""` · `POST ""` · `PUT /{id}` · `DELETE /{id}` · `POST /{id}/toggle` · `POST /{id}/run-once` · `GET /runs/{run_id}` · `POST /{id}/backtest` · `GET /{id}/metrics`；另 `GET /api/runs/{run_id}`

**设置 `/api/settings`**：`GET ""` · `PUT ""`（含 liq 参数校验）· `POST test-openai` · `POST test-gate`（DRY_RUN 下也会探测已存的 Testnet/Live Key；密钥只写不回显，返回 `*_configured` 与掩码）

**消息面 `/api/news`**：`GET state / calendar / week-summary / feed / confirm / windows/active / trust / settings / review-queue` · `PUT settings` · `POST settings/webhook-secret/rotate` · `POST settings/manual-token/rotate` · `POST review-queue/{id}` · `POST events` · `POST windows/{id}/release` · `POST calendar/import` · `POST calendar/seed-templates` · `POST feed/manual` · `POST webhook/ingest`

**健康/指标/实时**：见 §18（含 `GET /api/stream` SSE）。

---

## 20. 前端页面功能

**全局框架**：左侧菜单（交易总览 / 策略管理 / 消息情报 / 流水审计 / 系统设置）；顶栏状态标签（模式、行情源、Feed 延迟、编排器、Gate 状态、Ready 阶段、对账、私有 WS、AI 熔断/预算耗尽、News 阶段/信任度、**距强平**）+ 右上角 Kill Switch。

**数据获取**：Gate 通道由顶栏壳层持有一条 SSE 订阅（`GET /api/stream`），经 `SnapshotContext` 分发给各页面，页面内不再自己轮询 overview；黄金通道（`:8001` 无 SSE 端点）仍 5s 轮询，且标签页隐藏时跳过。

| 页面 | 功能 |
| --- | --- |
| **交易总览** `/` | 权益/今日盈亏、策略运行数、今日触发/拦截、敞口占比；K 线图（币种下拉，15m；成交以买卖箭头标在所属 K 线上，按 `execution_mode` 过滤且跳过无价成交；每 30s 刷新且不重置缩放）；**交易事件流**（中文时间线：一句话说明发生了什么 + 时间/价格/策略/持仓标签；相同事件合并为一行并标「重复 N 次」；按 `recent_decisions` 显示「结果：已下单 / AI 否决 / 风控拦截 / 本地止损已平仓」及决策时间，按「币种 + 事件时间窗」匹配审计记录、匹配不到就不显示；可按信号/平仓/手动筛选，原始 JSON 一键展开；黄金通道无事件源显示空状态）；活跃持仓表（方向/数量/开仓价/标记价/止损/止盈/保证金模式/保证金/止损版本/杠杆/浮盈亏/**强平价与距离**）+ 手动市价平仓 |
| **策略管理** `/strategies` | 列表（版本、类型、AI 开关、最新回测 PF/DD/n）；三步抽屉新建/编辑（下拉全中文：策略类型/市场/周期/触发价类型；**参数步骤按策略类型渲染**——EMA 回调/RSI 反转/动态网格/自定义规则各显示自己的字段，自定义规则提供「指标 比较符 阈值」的行编辑器；每个关键参数带 Tooltip 说明语义与影响）；启停、试运行、回测、事件窗对比、指标、归档 |
| **消息情报** `/news` | 阶段/信任/时钟/lease/窗口标签；刷新模板、手动创建事件、导入 CSV；日历、快讯 + 粘贴入库、复核队列；**风控姿态**（一句话结论 + 逐条约束中文行：禁开/撤单/滑点保护/持仓动作/杠杆上限/生效范围/可信度/故障策略/租约；窗口按「生效中 / 待触发」分组、剩余时间用天/小时、可人工解除；原始 JSON 折叠）；**确认数据**（每条指标一张卡：中文指标名 + 盘后 T+1/来源标签 + UTC 数据时间，已知字段逐行中文，`note` 原样作说明，来源可点，原始 JSON 折叠）；**数据源健康**（每个源一行：中文名 + 状态 + 最近成功相对时间 + 连续失败次数，失败详情折叠悬停；问题源排最前，顶部「数据可信度」与 x/y 正常计数）；NewsIntel 设置（含 Webhook 密钥/Token 轮换，危险项二次确认）。数据 15s 轮询，标签页隐藏时暂停 |
| **流水审计** `/logs` | 五 Tab：委托与成交、**仓位记录**（含开仓/平仓价、已实现盈亏、平仓原因、执行模式，`UNKNOWN_LEGACY` 表示历史行无原因）、AI 研判与风控审计（含决策快照）、对账记录、告警；各取最近 50 条 |
| **系统设置** `/settings` | 交易模式与行情源（CONFIRM LIVE）、账户安全中心与风险模式、高级风控设置（全局红线与强平距离）、AI 调用预算、Gate 写入限流与优先级、AI 供应商与 Gate 连接、告警配置、条件单 auto_size Testnet 核对 |

前端未覆盖：RSI/网格/自定义规则参数编辑器、NewsIntel 少数进阶阈值（`block_entries_min_severity` / `stale_after_hours` / `etf_outflow_alert_usd`，仅 API）、审计分页/筛选/导出（G-17）。

**代码 → 中文展示**：表格里的状态类字段统一走 `src/utils/labels.ts`（`final_action`、`signal_direction`、`status`、`side`、`close_reason`、`exec_channel`、`time_in_force`、`trigger`、`event_key`、`position_mode`、`pos_margin_mode`、策略类型/回测来源、新闻等级/影响范围），中文为主文、原代码放在 `title` 悬浮提示里；**未收录的代码原样返回**（新增枚举先让它出现，再决定怎么翻译）。执行模式故意保留英文（如“模拟（DRY_RUN）”），避免模拟/实盘看混。事件流也用同一套映射，不再维护第二份表。

---

## 21. 数据模型（SQLite，`backend/data/gate_ai_trader.db`）

| 分组 | 表 |
| --- | --- |
| 业务核心 | `strategies` `positions` `trade_orders` `trade_fills` `order_intents` `position_stops` `strategy_runs` |
| 审计/告警 | `audit_logs` `alerts` `reconciliation_runs` `strategy_metrics` |
| 配置 | `system_settings`（单行，含全部系统参数与密钥） |
| 迁移 | `alembic_version`（当前 head；建表/改列不再靠启动时 `create_all`） |
| 消息面 | `ni_calendar_events` `ni_window_state` `ni_constraint_snapshots` `ni_news_items` `ni_confirm_metrics` `ni_source_health` `ni_settings` `ni_raw_payload` `ni_reduce_progress` `ni_nonce` `ni_order_class` |

- 关键字段：`Position.pos_margin_mode`（cross/isolated）、`Position.leverage`、`protection_order_id`、`take_profit_order_id`、`stop_version`；`TradeOrder.protection_json`、`realized_pnl`、`requested_quantity`、`cancel_reason`。
- ⚠️ 密钥列名 `*_enc` 但**明文存储**——已确认的设计决定（本机单用户、只监听 `127.0.0.1`、本地 SQLite），`SECRETS_MASTER_KEY` 配置项已删除。字段命名仅为历史遗留，**不得对外声称已加密**；写入原文、读出只给掩码（G-21）。

---

## 22. 配置参数清单（`system_settings`，括号内为默认值）

### 22.1 交易与硬风控

`account_equity_usdt`(10000；非 DRY_RUN 对账时用交易所余额覆盖) · `max_open_positions`(3) · `max_position_notional_pct`(0.25) · `max_total_notional_pct`(0.5) · `max_exposure_multiple`(3) · `max_leverage`(5) · `cooldown_seconds`(900) · `max_orders_per_day`(100) · `max_open_orders`(20) · `daily_loss_limit_pct`(5%) · `strategy_daily_loss_pct`(3%) · `daily_max_loss_usdt`(300) · `consecutive_loss_pause_count/hours`(4/4) · `max_consecutive_losses`(5) · `max_unrealized_loss_usdt`(200) · `max_drawdown_pct`(15%) · `max_price_deviation_pct`(1%) · `min_notional_usdt`(5) · `min/max_stop_distance_pct`(0.3%/5%) · `funding_rate_max`(0.1%) · `funding_adverse_window_minutes`(15) · `max_expected_funding_cost_pct_of_risk_budget`(10%) · `block_on_stale_funding_data`(true) · `max_unprotected_ms`(3000) · `open_limit_timeout_seconds`(15) · `max_market_data_age_ms`(3000) · `max_slippage_pct`(0.5%，平仓滑点监控) · `reconcile_interval_seconds`(60) · `dashboard_poll_interval_seconds`(5, 💤 字段仍回传，但 Gate 走 SSE、黄金固定 5s，前端已不读此值) · `trading_day_timezone`(Asia/Shanghai) · `auto_flatten_on_drift`(false) · `alert_webhook_url` / `alert_silence_seconds`(300)

### 22.2 保证金与强平防护

| 参数 | 默认 |
| --- | --- |
| `min_margin_ratio` / `margin_ratio_warn` / `margin_ratio_reduce` | 0.2 / 3.0 / 1.5 |
| `margin_auto_reduce` | true |
| `margin_reduce_ratio`（单步最大削减比例） | 0.5 |
| `liq_watch / warn / critical / flatten_distance_pct` | 10% / 5% / 3% / 1.5% |
| `liq_target_distance_pct` | 6% |
| `liq_reduce_cooldown_sec` | 30 |
| `liq_monitor_interval_sec`（≥1） | 5 |
| `min_liq_distance_pct` | 8% |
| `stop_to_liq_ratio_max` | 0.5 |
| `liq_maintenance_rate_assumed` | 0.5% |
| `liq_auto_lower_leverage` | true |

### 22.3 AI / Gate 限流

`ai_min_interval_seconds`(60) · `ai_max_concurrency`(3) · `ai_daily_call_limit`(500) · `ai_daily_token_limit`(500000) · `ai_daily_cost_limit_usd`(10) · `ai_timeout_ms`(8000) · `ai_failure_policy`(BLOCK_OPEN) · `ai_max_calls_per_minute`(10, 💤) · `gate_write_min_interval_ms`(20) · `gate_cancel_min_interval_ms`(10) · `gate_rate_limit_backoff_ms`(200) · `protective_order_priority`(true)

### 22.4 NewsIntel 默认值

`core/news_intel/defaults.py`：窗口前/后 30/60 分、`b_max_leverage`=3、`reduce_ratio`=0.3、`reduce_retry_max`=5、`cooldown_min_a/b`=30/15、`merge_gap_min`=15、`lease_ttl_sec`=120、`lease_heartbeat_sec`=30、`etf_outflow_alert_usd`=5e8、`stale_after_hours`=6、`calendar_poll_min`=60、`news_poll_sec`=30、`confirm_poll_min`=15、`webhook_max_bytes`=65536、`webhook_rate_per_min`=60、`manual_rate_per_min`=10、`atr_timeframe`=5m、`atr_period`=14、`tick_sec`=5、`window_archive_hour`=3 等。

### 22.5 环境变量（`.env`）

`BIND_HOST`、`BIND_PORT`、`DATABASE_URL`、`APP_DATA_DIR`。

> `SECRETS_MASTER_KEY` **已移除**：它零引用且名字误导。密钥、供应商配置等仍在系统设置界面里配（密钥为明文存储，见 G-21）。

---

## 23. 脚本与测试

### 23.1 自动化测试（`backend/tests`，pytest）

`tests/conftest.py` 有 autouse fixture，每个用例前后调 `bus.reset()`（全局单例隔离，避免用例顺序依赖）。

| 文件 | 覆盖 |
| --- | --- |
| `unit/test_constraint_merge.py` | 约束合并矩阵 |
| `unit/test_risk_guard_order.py` | 风控顺序 |
| `unit/test_p0_fixes.py` | PnL 结算、残留条件单、交易所侧止盈止损/强平识别、迟到成交接管、WS 入账、Kill Switch 撤单、新增风控规则、本地止盈、回测出场口径、手续费/资金费、滑点监控、保证金自动降仓、**强平设置校验、开仓前预检、监控失败安全、直接降仓后的 QTY_SYNC** |
| `unit/test_liq_guard.py` | 强平价/`Q_max`/反推杠杆/混合账户权益/`from_exchange` 保证金 |
| `unit/test_tier1_safety.py` | UNKNOWN 接管、watchdog 重启、release 后不重进、reduce_stuck、**部分成交记账** |
| `unit/test_tighten_rollback.py` | tighten 超时回滚与故障注入 |
| `unit/test_order_fill_report.py` | 下单回报解析（Gate `size` 带符号、market IOC 的 `finished`/`left`/`finish_as` 判定） |
| `unit/test_position_mode_and_liq.py` | 持仓模式解析（逐仓 + 全仓限额共存时不得误判） |
| `unit/test_orchestrator_event_flow.py` | `_handle_event` 各早退分支与 happy path 的可观测结果（只断言落库状态，拆函数后依然有效） |
| `unit/test_snapshot_stream.py` | SSE 快照：不重复拉交易所（权益缓存）、`status_signature()` 在急停/对账/强平级别变化时确实变化、`overview.recent_decisions` 只取最近 20 条且倒序（事件流结果行的来源） |
| `unit/test_alembic_migrations.py` | 空库升级到 head 与 `models.py` 零漂移；`run_migrations_sync()` 幂等；老库自动 stamp + 升级不丢数据；`downgrade base` 可往返 |
| `unit/test_shared_bus_reset.py` | `bus.reset()` 逐字段回归（防状态泄漏） |
| `unit/test_market_feed_history.py` | 回填（含 4h、冷缓冲重建、短历史不置 done）、降级取真价/不造 K 线/不喂 K 线、切换行情源清缓冲、`merge_klines` 边界 |
| `unit/test_news_ff_calendar.py` | FF 周历过滤（USD+High/Medium+家族白名单、FOMC 剔除、`m/m`+`y/y` 合并）、id 稳定性、upsert 幂等、429 退避、信任度夹取 |
| `unit/test_news_crypto_rss.py` | Cointelegraph 解析（带描述）、单源失败隔离、bootstrap 不重放、默认只入库不开窗、`auto_window` 才开 COOLDOWN、去重/时效 |
| `unit/test_news_settings_api.py` | 设置契约（`DEFAULTS` 减 `SettingsIn` 减只读白名单 为空）、数据源开关往返、ETF 阈值 0 真正生效 |
| `chaos/test_chaos_matrix.py`、`chaos/test_idempotency.py` | 混沌矩阵与幂等 |

运行：`cd backend; .\.venv\Scripts\python -m pytest tests/unit tests/chaos -q`。

### 23.2 脚本（`backend/scripts`）

| 脚本 | 用途 |
| --- | --- |
| `verify_gate_fields.py` | 只读核对 Gate 接口字段（LIVE/TESTNET） |
| `testnet_e2e.py` | Testnet 完整闭环（开仓、条件单、触发、对账、Kill Switch、WS） |
| `testnet_liq_guard_e2e.py` | 强平防护端到端（场景 A–F） |
| `testnet_open_check_probe.py` | 开仓前强平预检估算 vs 交易所真值 |
| `testnet_mixed_margin_probe.py` | 全仓+逐仓混合账户强平价 |
| `testnet_liq_probe.py` `testnet_cross_probe.py` `testnet_multi_cross_probe.py` `testnet_isolated_short_probe.py` `testnet_short_mixed_probe.py` `testnet_qmax_probe.py` `testnet_qmax_multi_probe.py` `testnet_close_other_probe.py` `testnet_partial_open_probe.py` `testnet_partial_close_probe.py` | 强平/全仓/逐仓/部分成交等专项探测 |
| `smoke_followups.py` | 冒烟 |
| `testnet_partial_fill_probe.py` | IOC 部分成交真实报文 → `parse_order_fill` / `reduce_position_market` / `close_position_market` 记账（实测 19/19） |
| `testnet_notional_ceiling_probe.py` | 实测账户能堆多少名义价值、够不够跨风险限额档位 |
| `testnet_cross_tier_qmax_probe.py` | 跨档 `Q_max`（T/L/R 三组；需余额达到该合约档位门槛） |
| `sync_news_calendar.py` | 手动补拉日历（默认尊重 4h 节流，`--force` 立即重拉） |
| `clear_unknown_intents.py` | 解 UNKNOWN 意图导致的全局禁开仓（默认只报告，`--yes` 跑一轮对账，`--force` 强制置 FAILED） |
| `reset_trading_data.py` | 重置交易历史（默认干跑；`--yes` 才删，自动 `sqlite3.backup()` 到 `data/backups/`，`--keep-news` 保留 NewsIntel 抓取表）——保留 API Key / 执行模式 / 阈值 / 策略 / 日历 |

### 23.3 工具链与 CI（`.github/workflows/ci.yml`）

- 后端：`ruff check app tests scripts`（`backend/ruff.toml`，`line-length=120`，规则集刻意收窄）+ `python -m pytest tests/unit tests/chaos -q`；CI 会先跑一次 `init_db()`（同时验证全新库安装路径）。
- 解释器与依赖：CI、`backend/.venv`、`gold-backend/.venv` 全部 3.13（同机同版本）；CI 只装 `requirements.lock`（按本机已装版本、`--universal` 解出的完整 pin 集），`requirements.txt` 只留人工维护的 floor。两者的漂移由 `tests/unit/test_requirements_lock.py` 卡住。
- 警告策略：`pytest.ini` 为 `filterwarnings = error`，新依赖的弃用警告会当场变红；仅 `fastapi` 0.165 的 `opentelemetry._logs` 一条带原因豁免。已知警告清零前是 832 条。
- 黄金后端：单独一个 `windows-latest` job（唯一在 Windows 上跑的 job，因为 `MetaTrader5` 只有 win_amd64 wheel）——`ruff check app`（`gold-backend/ruff.toml`，规则集与后端对齐）+ `import app.main` 冒烟 + `init_db()` 建表冒烟。无测试套件。
- 前端：`npx tsc -b --noEmit` + `npx eslint src` + `npm run build`；本地脚本 `npm run lint / typecheck / build / format`。
- 副本卡口：CI 里对 `backend/` 与 `gold-backend/` 的 `app/core/{strategy_engine,indicators,clock}.py` 跑 `diff -u`，单边修改或注释不一致直接失败（G-26）。
- 未接入：`ruff format` 与 prettier 不进 CI（不强制格式化），无 git hook，靠 CI 拦。

---

## 24. 已知缺口与限制

> 以下沿用 `Functional-Spec-v1.0.8.md` 第 21 章编号。G-01 ~ G-08（已实现盈亏、交易所侧平仓、出场、残留条件单、迟到成交、WS 入账、Kill Switch 撤单、风控红线）与 G-18（交易日口径）已完成。

### 24.1 缺口清单

> 分两块：已闭环的保留编号便于对照旧文档，未解决的才是真的欠账。

#### 已闭环（保留编号便于对照旧文档）

| 编号 | 修法 | 验证 |
| --- | --- | --- |
| G-09 | ✅ 真实数据源（v1.3）：FOMC 官方（federalreserve.gov）+ 宏观发布（ForexFactory 周历）+ crypto 快讯（Cointelegraph RSS，默认只入库进复核队列）。⚠️ 仍无**付费级快讯推送**（CryptoPanic 免费档已停） | `docs/NewsIntel-v1.3.md` |
| G-11 | ✅ K 线启动回填（v1.0.10 §2.1）：300 根 × 4 周期，失败退避重试 | `test_market_feed_history.py` |
| G-12 | ✅ 降级取真实价（v1.0.10 §2.3）：`raw.last_price/mark_price`，不喂 K 线，仍禁开仓 | 同上 + `_tick_rest` 用例 |
| G-22 | ✅ 写接口鉴权：非 GET 的 `/api/*` 需 `X-Local-Token`（`app/main.py::_require_local_token` / `app/core/local_auth.py`；令牌在 `%LOCALAPPDATA%\gate-ai-trader\api.token`）。GET/SSE 仍开放（`EventSource` 不能带头）；webhook/manual 端点保留各自鉴权。⚠️ 读接口仍未鉴权 | `tests/unit/test_local_auth.py` + 401/200 实测 |

#### 未解决

| 编号 | 缺口 | 影响 |
| --- | --- | --- |
| G-10 | 复核队列无闭环（误报不屏蔽） | 误报词反复触发 |
| G-13 | 现货只有信号，无下单通路 | spot 策略在 Testnet/Live 会走合约 |
| G-14 | 信号不严格"每根 K 线一次" | 靠冷却/持仓数兜底 |
| G-15 | `CANCELED`/`CANCELLED` 拼写并存 | 统计筛选可能漏 |
| G-16 | auto_size 核对不持久化、不作为 LIVE 门槛 | 依赖人工纪律 |
| G-17 | 前端覆盖不全（参数编辑器、分页/筛选/导出） | 部分能力需直接调 API |
| G-19 | Toast 注入面 | 外部标题进入告警文案 |
| G-20 | 手动事件时区固定 UTC | 易误填 |
| G-21 | 密钥明文入库（**已确认的设计决定**，不是 bug） | `*_enc` 字段名仅历史遗留；备份/网盘同步/截屏/本机恶意软件可能带走明文 |
| G-23 | AI 费用固定单价估算 | 预算仅粗略限流 |
| G-24 | 无外部指标持久化/可视化 | — |
| G-25 | 无定时备份/无备份自动化（**Alembic 已接入**，手写 `_COLUMN_MIGRATIONS` 已删） | 只能手工跑备份；复制 `.db` 会丢 WAL 未合并写入，必须用 `sqlite3.backup()` |
| G-26 | 策略数学代码有两份副本：`app/core/indicators.py` 与 `strategy_engine.py` 在 `backend/` 和 `gold-backend/` 逐字节相同 | 只改一边**不会报错**，只会让 Gate 与黄金用同一份 `params_json` 算出不同信号。**CI 已加 `diff -u` 卡口**（v1.0.10 §2.8），单边修改会直接红 |
| G-27 | 内存状态重启即丢（K 线、释放守卫、takeover、AI 节流时间戳） | 需对账重建；K 线已由启动回填补齐（v1.0.10 §2.1），其余仍靠对账/重新进入 |

### 24.2 强平防护专项的未验证/待办

**2026-12-25 Testnet 复测（跑之前必须停掉 Gate 后端，否则它的 `liq_guard` 会抢先处置探针的仓位；明细见 [LIVE-Readiness](./LIVE-Readiness.md) §4）**：

- ✅ `margin_auto_reduce` 自动减仓/全平实际下单路径：`testnet_liq_guard_e2e` 42/42（A–F 六场景）。
- ✅ 跨档 `Q_max`：`testnet_notional_ceiling_probe` 2/2（本账户 119,710 USDT 上限，远低于 BTC 第 1 档 100 万）；`testnet_cross_tier_qmax_probe` 9/9（TOSHI 实测 Gate **边际分档计费**：r_eff 3.0750%→3.0973% 而非整档跳变；跨档两侧 `cross_liq` 与交易所一致；`plan_cut` 减回第 1 档后 r_eff 回到 3.0750%）。
- ✅ long 5× 预检组合：`testnet_open_check_probe` 30/30（六组合全部开成并验证）。
- ✅ 平逐仓腿对全仓强平价的影响：新增 `testnet_mixed_close_probe` 12/12（`simulate_remove` 预测 6.3148% vs 交易所 6.3175%）。
- ✅ 单/双仓 `Q_max`、混合账户、逐仓空头、单/多仓全仓、liq 字段与 WS positions：分别 30/30、28/28、10/10、12/12、9/9、9/9、13/13（WS positions 不含 `mark_price`，`liq_guard` 读 REST，不依赖）。
- ⚠️ `fill_ingest` 对 `t-lqx-` 成交的处理仍仅靠单测，未单独用探针核对。
- 📝 WS 驱动监控：现状就是 5s 轮询 `liq_guard.evaluate`（非缺陷）。

> 复测时发现并修复的探针问题：IOC 部分成交应按 `filled_quantity` 推进（`testnet_qmax_probe`/`testnet_qmax_multi_probe`）；`testnet_cross_tier_qmax_probe` 的 r_eff 断言改为边际分档并容差考虑 tick 舍入；`testnet_liq_probe` 的 Q2 改用 `r_eff = maintenance_margin / notional`（position 的 `maintenance_rate` 字段不是有效费率）。
> 探头会消耗测试网资金：2026-12-25 全套复测后测试账户权益 1969 → 350 USDT。

### 24.3 上线前建议人工事项

1. 以 Testnet 完整跑通一轮策略闭环（`testnet_e2e.py` + 启动后端让策略真实出信号）。
2. 重启后端以加载最新代码（旧进程仍运行旧逻辑）。
3. 若曾在对话/聊天中粘贴过 API Key，建议删除并重建。
4. 评估 LIVE 前是否补 G-21（密钥加密）；G-22 写接口鉴权已补（`X-Local-Token`，GET/SSE 仍开放）。
5. 历史数据脏了先跑 `scripts/reset_trading_data.py`（先干跑），**不要删库重建**（会连密钥和新闻日历一起丢）。
6. 备份 `backend/data/` 前确认用 `sqlite3.backup()`，并意识到备份里含明文密钥。
7. 上线前跑 `python -m scripts.prelive_check`（只读：健康/迁移/风控/备份/Key/auto_size/看门狗）并对照 [LIVE-Readiness](./LIVE-Readiness.md)；每日自动备份由 `python -m scripts.backup_db` + 计划任务 `GateAITrader-DailyBackup` 负责（WAL-safe、保留 30 份）。24.2 的复测项与探针脚本对照见该文档 §4。

---

## 25. 能力矩阵速览

| 能力域 | 完成度 | 备注 |
| --- | --- | --- |
| 行情与信号 | ✅（Mock / WS / REST 降级 / 历史回填） | 降级与回填均已闭环（v1.0.10）；降级期间仍禁开仓 |
| 策略（4 类） | ✅ | 网格为区间信号；自定义规则无编辑器 |
| AI 研判与预算/熔断 | ✅ | |
| 开仓前硬风控（23 项） | ✅ | 含强平预检、自动降杠杆 |
| 强平距离监控与自动降仓 | ✅🧪 | 自动处理默认**开**（v1.0.10）；大额跨档未验证 |
| 下单与保护链路 | ✅🧪 | 仅限价开仓；仅单向持仓；仅合约 |
| 本地止损/止盈 | ✅ | 双通道、保守价 |
| 平仓与盈亏结算 | ✅🧪 | 手续费/资金费入账 |
| 对账与私有 WS | ✅🧪 | 迟到成交接管、QTY_SYNC、交易所侧平仓识别 |
| Kill Switch | ✅🧪 | 不平仓 |
| 时间同步 | ✅ | |
| NewsIntel | ✅（机制 + 真实源） | FOMC 官方 + FF 周历 + Cointelegraph RSS；无付费级快讯推送 |
| 回测 | ✅ | 不模拟强平 |
| 告警/日报 | ✅ | Toast + Webhook |
| 前端 | ✅（5 页） | 部分后端能力无界面 |
| 前端实时通道 | ✅ | Gate 走 SSE（`/api/stream`）；黄金通道仍轮询（无 SSE 端点） |
| 工程化（迁移/工具链/CI） | ✅ | Alembic + ruff + eslint/tsc + GitHub Actions；`ruff format`/prettier 未进 CI（不强制格式化），无 git hook |
| 鉴权 | 写接口 ✅（`X-Local-Token`，G-22）；读接口 / 密钥加密 ❌ | 读接口仍开放（SSE 不能带头）；密钥明文（G-21，已确认的设计决定） |
