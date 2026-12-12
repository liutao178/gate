# 行情可靠性专项（启动回填 · WS 降级 · 率假设自检 · 意图释放）

**版本：v1.0.10 工程变更记录**
**日期：2026-12-11**
**涉及：`backend/app/core/market_feed.py`、`gate_client.py`、`liq_guard.py`、`reconciler.py`、`shared_bus.py`、`snapshot.py`、`frontend/src/App.tsx`、`scripts/clear_unknown_intents.py`**
**背景：** 上 LIVE 前评审提出的四条：①K 线无历史回填 ②WS 降级不真取价 ③`Q_max` 跨档未验证 ④`margin_auto_reduce` 默认关闭。
① ② ③ 已落地（④ 为产品决策，按你的拍板：**上 LIVE 前直接打开 + 显性化**）。

---

## 1. 两条问题的共同病根

行情只活在内存里：`bus.klines` 是 `deque(maxlen=500)`，`gate_client` 原先**没有任何 K 线接口**，
也没有落库。于是：

- **重启后**没有任何历史 → 策略要等 40 根实时 K 线才触发（`market_feed.py` 的门槛）。
- **WS 断线时**没有第二个价格源 → 旧 `_tick_rest` 把**缓存价**当成新价重新发布。

两者的净效果都是"策略不动了"，且都不报错。

---

## 2. 改动清单

### 2.1 启动 K 线回填（`gate_client.get_candlesticks` + `MarketFeed._backfill_loop`）

| 项 | 值 | 说明 |
| --- | --- | --- |
| 接口 | `GET /futures/{settle}/candlesticks`（公开，无签名） | 字段 `t/o/h/l/c/v`，已对线上接口核对 |
| 每周期根数 | `BACKFILL_BARS = 300` | 5m≈25h、15m≈3天、1h≈12天、4h≈50天 |
| 周期 | `BACKFILL_TFS = 5m/15m/1h/4h` | 4h **必须**在这里：WS 只订阅 5m/15m/1h，靠实时数据 4h 永远凑不满 40 根（=160 小时） |
| 时机 | 启动跑一次；WS 断线恢复后再跑一次补缺口 | 失败按 5s/20s/60s/180s/600s 退避重试，只告警一次（`KLINE_BACKFILL_FAILED`） |
| 合并 | `bus.merge_klines()`：只用"不早于末根"的 bar | 不许改写已有历史，否则指标会在盘中悄悄跳变 |

回填前 vs 回填后（15m）：

| | 首根信号最早时间 |
| --- | --- |
| 回填前 | 重启后 40 × 15m = **10 小时** |
| 回填后 | 重启后**秒级**（`len(candles) >= 40` 立即满足） |

### 2.2 预热进度可见（`bus.kline_progress` / `bus.kline_backfill`）

空 buffer 的唯一症状原是"策略就是不触发"，没有任何提示。现在 `_evaluate_strategies` 每轮把
每个 RUNNING 策略的 `{bars, needed, eta_min}` 写进 `bus.kline_progress`，随 `status_snapshot()`
进 SSE：

- 顶栏出现 `预热 BTC_USDT:15m 12/40 · 约 7h`（多条时取最慢的一条，`+N` 表示还有几条）；
- 回填失败时该标签转红；
- `status_signature()` 纳入"每对周期是否就绪 + 回填是否完成"，SSE 立刻推一帧，不用等 5 秒周期。

### 2.3 WS 降级：真取价、真判定、不污染 K 线

| 旧行为 | 新行为 |
| --- | --- |
| `_ = meta` 把 contracts 返回丢掉，再用**缓存价** `bus.set_price(last, last)` | 从 `meta["raw"]` 取 `last_price` / `mark_price` 发布**真实价格**（与 `stop_monitor._rest_poll` 同一字段） |
| 降级期间每 0.5s 用冻结价喂 `_update_candle` → 平线永久留在 `bus.klines` → ATR 塌陷 → 止损贴脸 | 降级期间**只更新价格**，不产生任何 K 线 |
| 降级触发条件是 `if self._last_ws_msg_ms:` —— WS 连上但一条消息都没收到（订阅/解析写错）时**永远不降级、不告警** | `_ws_silent_seconds()`：首条消息前从连接时刻起算，30s 无消息即降级 |
| `gate_ws` 导入失败时每 0.5s 重新 spawn 一个必死的任务 | `_ensure_ws()` 限速 60s 一次 + 首次 P0 `WS_UNAVAILABLE` |
| 降级期间 WS 任务死掉则**永不重启**（`_rest_fallback` 挡住了重启分支） | 只有"任务还活着"才跳过重启，死掉的 60s 重试一次 |
| 恢复是静默的 | 恢复发 P1 `WS_RECOVERED`，并触发一次补拉 K 线 |
| 前端顶栏始终显示"行情: Gate WS" | 按 `market_source` 显示 `REST 兑底 · 禁开仓` / `WS 无数据 · 禁开仓` / `行情过期 · 禁开仓` / `WS 不可用 · 禁开仓` |

**开仓判定仍然 fail-closed**：`open_blocked_stale_market = (价格不新鲜) or (处于 REST 兜底)`。
REST 真实报价只让止损与仪表盘变准，**不会**解除开仓禁令。

---

### 2.4 维持保证金率假设自检（`liq_guard.rate_assumption_low`）

开仓侧的 `projected_room` 用的是静态配置 `liq_maintenance_rate_assumed`（默认 0.5%），而 Gate 按风险限额分档收费
（`docs/Gate-v1.0.9-防爆仓专项.md` §23.5：BTC 100 万 / ETH 20 万 USDT 起档，第 3 档 0.5%、第 7 档 1.0%）。账户一大，这个假设就变乐观，
杠杆下调/拒单会放行到离强平更近的位置。

现在每轮 `liq_guard.evaluate` 用交易所的 `maintenance_margin` 反推实际 `r_eff = mm / (qty × mark)`：

- 超过假设 10%（`RATE_ASSUMED_TOLERANCE = 1.1`）→ P2 `LIQ_RATE_ASSUMED_LOW` + WARNING 日志，
  消息里直接给出建议值和名义价值；
- 阈值为什么是 10%：档位 1 实测 0.475% vs 假设 0.5%（档内噪声，不报），档 2 的 0.525% 也不报，
  档 3 的 0.575% 才报；
- 观测值同时写进 `bus.liq_rate_observed` / `bus.liq_rate_assumed`（进 `status_snapshot` 与 SSE 签名），
  顶栏在假设偏低时显示 `r 假设偏低 0.575%>0.500%`。

**这个告警不影响监控本身**：强平监控直接取交易所的 `liq_price`，`plan_cut` 每轮重算 `r`；
它只针对"开仓前估算"这一条静态假设。

---

### 2.5 `margin_auto_reduce` 默认开启 + 状态显性化

决策（用户拍板）：**上 LIVE 前直接打开**。理由：默认关时 CRITICAL 与 FLATTEN 走同一分支，
都只发 P0 `LIQ_ACTION_PENDING`——看见风险而不动作是更坏的失败模式；而 1.5% room 在 20x 下
几乎就是一根插针的距离，FLATTEN 这档本身近乎不可达，真正的处置点在 CRITICAL(3%)。

代码已区分“减仓”与“全平”（CRITICAL：全仓按 `Q_max(target)` 减仓、单步 ≤50%；逐仓全平；
FLATTEN 才全平），所以“开”不等于允许随便全平。

落地四件事：

| 项 | 实现 |
| --- | --- |
| 默认值 | `models.SystemSetting.margin_auto_reduce`、`schemas`、`api/settings` 三处默认改 `True` |
| 已有安装 | Alembic 数据迁移 `c7b1e4a20d58_enable_margin_auto_reduce`（列默认是 Python 侧的，不改存量行） |
| 开关可读 | `liq_guard.evaluate` 每轮写 `bus.margin_auto_reduce`，进 `status_snapshot` 与 SSE 签名；顶栏显示「自动处置: 开/关」 |
| 关掉也要说出来 | 关闭时每进程一次 P1 `LIQ_AUTO_REDUCE_OFF`（不是每 5 秒），文案直接指向设置项 |

开关保留：系统设置 → 强平距离防护 →「强平风险自动处置」。关闭后行为与旧版一致（只告警不下单）。

### 2.6 UNKNOWN 意图不再永久堵死开仓

上 LIVE 自检发现：`order_intents` 是“先落库再发单”，崩在“已写 `SENT`、交易所侧还没有单”的窗口里，
该意图永远不匹配任何**未成交**订单 → 置 `UNKNOWN` → `reconcile_ok=False` →
`RiskGuard` 对**所有品种**返回 `RECONCILE_REQUIRED`，而 UNKNOWN **没有超时、没有重试上限、没有清理入口**。
重启无效，只能改库——即“重启一次 = 当天（甚至更久）不能开仓”。

修法是三重确认后才释放（`reconciler._release_unknown_intents`），任一条件不满足就继续堵着：

| 判定 | 结果 |
| --- | --- |
| 年龄 < `UNKNOWN_INTENT_RELEASE_SEC`(300s) | 继续阻断（成交可能还在 WS 路上） |
| `/orders?status=finished` 有 matching 单 | 置 `FILLED`/`CANCELED` + P1 `INTENT_RESOLVED_FROM_HISTORY`，持仓差异交回对账 |
| 无历史单 + 本地与交易所该品种持仓一致 | 置 `FAILED`（写入 `last_error`）+ P1 `INTENT_RELEASED`，解除阻断 |
| 无历史单但持仓不一致 | 保持阻断（这个“看不见的仓”可能就是它的成交） |
| 历史查询失败 | 保持阻断（宁可不开，不盲放） |

配套：

- 新接口 `gate_client.list_finished_orders()`（`status=finished`）；匹配复用原来的 `text` 后缀 / 交易所 id。
- 逃生口 `python -m scripts.clear_unknown_intents`：默认只报告每个意图的判定；`--yes` 跑一轮真实对账；
  `--yes --force` 把剩下的直接置 `FAILED`（仅当你确认单没出去）。写前自动 WAL 安全备份。

### 2.7 实时 K 线不再编造成交量

`market_feed._update_candle` 原来用 `self._rng.gauss(10, 3)` 给实时 bar 生成成交量，而 `on_ticker` 每个 tick 都走它；
`on_candle` 从 WS 拿到的真实 `v` 随后被同 ts 覆盖。后果：图表成交量柱是噪声，
`compute_snapshot.volume_ma` 也是假值，而这份指标快照会作为 `"indicators"` 进 `openai_agent` 的 prompt。

策略层不受影响（`strategy_engine.py` 里 `volume` 零引用），但数据仍然不应造假。现在是：

| 来源 | volume |
| --- | --- |
| `on_candle`（WS 5m/15m/1h） | 交易所真实值，经 `_apply_candle_volume` 回灌给 ticker 维护的同一根 bar |
| `on_ticker`（4h、或 candle 未到达前） | **0**（表达“未知”，不是噪声）；新建 bar 时优先沿用已回填的部分 bar 值 |
| `_tick_mock` | 显式传 `volume_delta`，仿真是仿真的事 |

### 2.8 两份策略副本加上 CI 卡口

CLAUDE.md §1 要求 `backend/` 与 `gold-backend/` 的 `strategy_engine.py` / `indicators.py` 逐字节相同，
但实际已经漂移过一次（gold 侧多了一个没用到的 `Optional` import）。现在 CI 的 backend job 增加一步
`diff -u`，不一致直接失败。同时把 gold 侧多余的 import 删掉，两份恢复一致。

### 2.9 止损监控不再每符号拉全量持仓

`stop_monitor._rest_poll` 原先把 `get_positions()` 写在 per-symbol 循环里，而它一次就返回所有合约：
3 个持仓 = 3 次签名 REST/秒。现抽出 `_poll_marks_once()`，每轮只拉一次（1 req/s）。

### 2.10 IOC 部分成交在真实交易所上验证过

`scripts/testnet_partial_fill_probe.py`（2026-12-12，Testnet，**19/19 通过**）。

如何稳定造出部分成交：reduce-only SELL **LIMIT IOC** 挂在买一价，只吃买一这一档；
下单量大于该档挂单量，必然剩下一部分。不依赖波动或盘口深度。

真实响应形状（这是单测无法验证的部分）：

```json
{"status": "finished", "finish_as": "ioc", "size": -20, "left": -10, "fill_price": "47531.1"}
```

要点：`left` 也是**带符号**的（卖单为负），`parse_order_fill` 取 `abs()` 后算出 filled=10 / left=10。
零成交时 `finish_as=ioc, left=size` → `_live_place_order` 返 `NO_FILL`。

记账验证（同一份真实响应回放）：

| 场景 | 结果 |
| --- | --- |
| `reduce_position_market` | 只记成交的 10 张，仓位保持 OPEN（190→180），order `PARTIALLY_FILLED`、`requested_quantity` 仍为 190，硬止损数量同步 |
| `close_position_market` | 不把本地仓位标 CLOSED，而是 `RECONCILIATION_REQUIRED`；order `UNKNOWN`；平仓意图 `FAILED`（终态，因此不会触发 §2.6 的开仓阻断） |

两份真实响应已固化为单测固定值（`tests/unit/test_order_fill_report.py`）。

### 2.11 Testnet 能堆多少名义价值（跨档可行性实测）

`scripts/testnet_notional_ceiling_probe.py`（2026-12-12，Testnet）。开仓分块、吃满保证金为止，然后全平并
恢复 50x。

**BTC_USDT（125x 上限）**

| 账户 available | 实测最大名义 | 有效倍数（对已用保证金） | 停手原因 |
| --- | --- | --- | --- |
| 112.57 USDT | 11,677 USDT | 110.9x | `INSUFFICIENT_AVAILABLE` |
| 87.12 USDT | 8,604 USDT | 113.5x | `INSUFFICIENT_AVAILABLE` |

要点：`leverage_max = 125x` **拿不到**。Gate 按档位 `initial_rate`（0.8%）加费用缓冲收保证金，
实际约 **已用保证金的 113x / 权益的 99x**。所以「能堆多少」≈ `权益 × 99`。

**跨档要多少权益**（`tier1_limit / 实际倍数`）：

| 合约 | 档 1 上限 | 打到底需要的权益 |
| --- | --- | --- |
| BTC_USDT | 1,000,000 | ~10,100 USDT |
| AAVE_USDT | 5,000 | ~92 USDT |
| DOGE_USDT | 10,000 | ~118 USDT |
| TOSHI_USDT / TRUMP_USDT | 1,000 | ~55 USDT（见下） |

**一个必须注意的陷阱**：用档 1 的最高杠杆去冲档 1 上限，会在边界上被
`RISK_LIMIT_EXCEEDED` 拦住（实测 TOSHI 928/1,000 名义就停）。因为超过档 1 名义后，杠杆必须降到
档 2 的 `leverage_max`（TOSHI 25x → 20x）。正确做法是**直接用档 2 允许的杠杆**去持那个仓位：

> TOSHI_USDT：档 1 上限 1,000（mr 3.0%），档 2 上限 2,000（mr 4.0%）。
> 持 1,100 名义（刚过档 1）在 20x 下需 55 USDT 保证金 → 当前余额（~71 USDT）**足够**，
> 最高可到 ~1,400 名义（档 2 内，档 3 需 >2,000 名义 / 120 USDT）。

所以「跨档 `Q_max`」不必等一万美元：用 TOSHI/TRUMP 这种档 1 上限很低的山寨就能真实跨档。

**余额会被手续费吃掉**：每跑一轮“堆满 + 全平”约 ~6 USDT（taker 0.05% × 2 × 名义），
112.57 → 48.05 就是几轮探针的代价（BTC 那种 1 万名义的轮次单轮就烧 ~11 USDT）。
要堆更大名义得去 Gate Testnet faucet 领测试币。

### 2.12 跨档实测的进度与卡点

`scripts/testnet_cross_tier_qmax_probe.py` 已写好并在 Testnet 跑过，**已用真实数据验证到的部分**：

| 检查 | 结果 |
| --- | --- |
| TOSHI tier 1 内 752 USDT 名义：`cross_liq` vs 交易所 `liq_price` | 偏差 **0.0235%** |
| TOSHI tier 1 内 982 USDT 名义：同上 | 偏差 **0.1529%**（越接近档边界、r 的分母越小） |
| `r_eff` 在 tier 1 | 3.075% = mr 3.0% + 0.075pp |
| 跨档（tier 1 → tier 2） | ❌ 余额不够，**未跨成** |

**卡点数字**：TOSHI tier 1 上限 1,000 USDT，档 2 初始保证金率 5%，所以“刚跨过档 1”至少要
`1,000 × 1.05 × 5% = 52.50` USDT，再加上 Gate 为在途订单额外预留的保证金，实测可用 **~58 USDT**
才能稳跨（第一次跑时 58.19 USDT 在 982 名义处就报 `INSUFFICIENT_AVAILABLE`）。
现在余额 48.05 USDT，低于这个门槛 → 探针按设计拒绝执行。

**下一步只需一个动作**：去 Gate Testnet faucet 领测试 USDT（≥ 70 更稳），然后
`python -m scripts.testnet_cross_tier_qmax_probe` 即可自动跑完 T/L/R 三组检查。

---

### 2.13 评审修复（2026-12-12）

静态评审发现的真 bug 与两处隐患，均已修并配用例。

**① `UNKNOWN` 意图的历史查询失败被当成“无历史”缓存（真 bug）**

`_release_unknown_intents` 原先把异常写进 `history[symbol] = []`，下一轮 `if symbol not in history`
就短路，同一品种的**第二个**意图不会再查历史，直接进入“持仓一致→FAILED”分支——
正是文档要求“保持阻断”的那条路径。现已改用 `unreachable` 集合（失败不入缓存），
并补用例：`list_finished_orders` 抛 503 时，同品种两个意图必须都留在 `UNKNOWN`。

> 该用例已反向验证：把代码改回旧写法时测试失败，恢复后通过。

**② 回填与 WS 首帧竞争，导致“回填成功但没生效”**

`merge_klines` 只向前合并，而 WS 的 candlestick 首帧会先占住当前桶 → 历史全被丢弃，
而 `done` 只看 `failed`，于是 4h 永久停在 1/40。两处修正：

- `backfill_once`：缓冲不足 `NEEDED_BARS` 时先 `clear()` 再合并（此时没有策略在读这些 bar，
  重建安全；缓冲已就绪时仍然绝不改写历史）；
- `_backfill_attempt`：`done` 还要求每个周期合并后 ≥ `NEEDED_BARS`，否则继续重试并记入
  `bus.kline_backfill["short"]`（不给“取不到历史”的 P1 误报）。

**③ 运行中 mock → 实盘不清空行情缓冲**

`PUT /api/settings` 切到 TESTNET/LIVE 会强制 `mock_market=false` 且不重启：500 根 mock bar 会与
真实序列混在一起，`_candle_buckets` 里残留的 mock OHLC 会让第一个真实 tick 变成一根巨大振幅的 bar
（ATR 暴增 → 止损被拉宽）。现在 `_last_use_ws` 发生变化时调 `_reset_market_buffers()`：
清空 `bus.klines` / `_candle_buckets`、重置 `_backfill_done` 并请求一次补拉。

**④ 其他**

- `_refresh_market_state` 只看当前跟踪的品种（从 `allowed_symbols` 移除的品种不会再用一个永久过期的
  时间戳把开仓永久堵住）；
- 删掉 `"ts": ts if ts > 1_000_000_000 else ts` 这个恒等式；
- CLAUDE.md 的测试计数同步为 111。

---

## 3. 验证

```powershell
cd backend
.\.venv\Scripts\python -m pytest tests/unit tests/chaos -q     # 111 passed
.\.venv\Scripts\python -m ruff check app tests scripts
cd ..\frontend; npm run typecheck; npm run lint
```

`tests/unit/test_market_feed_history.py`（26 例）覆盖：

- `merge_klines` 的追加 / 去重 / 拒绝改写历史；
- 回填覆盖 4 个周期、单周期失败不影响其他、`mock_market` 不发请求；
- REST 兜底发布交易所价、不产生 K 线、无价格字段时不假装新鲜；
- 首条消息前按连接时刻计静默、`_refresh_market_state` 五种来源标签与开仓禁令；
- 降级/恢复各只告警一次、恢复后请求补拉；
- `kline_progress` 的 bars / needed / eta 计算。

`tests/unit/test_liq_guard.py` + `tests/unit/test_p0_fixes.py` 覆盖维持保证金率自检：
档内噪声不报、档位跳变报 P2、假设调高后静默、`bus.liq_rate_observed` 取最差仓位。

`margin_auto_reduce` 默认开启的端到端用例：新建设置行即为 `True`；CRITICAL 下自动减仓且不出现
`LIQ_ACTION_PENDING`；显式关闭后只告警一次 `LIQ_AUTO_REDUCE_OFF` 且 `bus.margin_auto_reduce=False`。

UNKNOWN 意图释放的四个场景（`_unknown_intent_is_released_only_after_confirmation`）：太新继续堵、
历史有单 -> FILLED、无单且持仓一致 -> FAILED、无单但持仓不一致 -> 继续堵。

成交量与请求量：`test_market_feed_history.py` 新增四例（ticker 不造量、candle 真值回灌并能在后续 tick 保留、
新 bar 沿用回填值、mock 显式累加）；另有四例覆盖回填与 WS 首帧的竞争（重建/不重建/短历史不置 done）
以及 mock → 实盘切换时丢弃仿真 bar；`test_p0_fixes.py` 新增 `_stop_rest_poll_makes_one_positions_call_per_pass`
断言两个符号只发一次 `get_positions`。

Testnet 端到端（2026-12-12，`scripts/testnet_liq_guard_e2e.py`）：A/B/C/E/F/D 六场景 **37/37 通过**，
收尾交易所 flat、杠杆已复原。IOC 部分成交已由 `scripts/testnet_partial_fill_probe.py` 单独验证（§2.10，19/19）。

数据迁移已在临时库上实测：`margin_auto_reduce=0` 的行在 `upgrade head` 后变为 `1`。

线上接口核对（2026-12-11，`GET /futures/usdt/candlesticks`）：`5m/15m/1h/4h` 各返回 300 根，
`t/o/h/l/c/v` 字段与解析一致。

---

## 4. 已知边界

- 回填只覆盖 `BUS`（默认 `BTC_USDT / ETH_USDT / SOL_USDT`）与 4 个周期，每轮 12 次公开请求；不做分页，
  300 根够 EMA50 与"当天断线"的缺口，不够补一周以上的停机（此时 K 线会有一段空洞——EMA/ATR 会偏，
  但不会崩）。
- `_tick_rest` 限速 1 次/秒（3 symbol ≈ 3 req/s），长时间降级不会打爆限频。
- 降级期间不开仓，因此"断线 3 小时恰好错过入场"是**预期行为**，不是 bug。

---

## 5. 重启后的收益与阻断（上 LIVE 运维参考）

| 重启后是否影响 | 项 |
| --- | --- |
| **已修：重启不再付出一天** | K 线历史由 REST 回填（§2.1），不再靠 40 根实时 bar 预热 |
| **已修：不会永久卡死** | UNKNOWN 意图经三重确认可释放（§2.6） |
| 自愈 | 启动对账失败（`RECONCILE_REQUIRED`）→ orchestrator 每轮重跑，`reconcile_ok` 恢复后自动回 `READY` |
| 故意保留（重启不重置） | 日亏额度（按 `trading_day_timezone` 的交易日）、连亏暂停、当日下单笔数、`equity_peak` 回撤、kill switch、`margin_auto_reduce` |
| 需人工 | `kill_switch` 开启、持续持仓漂移（`reconcile_ok=False`）、时间偏移 `CLOCK_SKEW` |

---

## 6. 本稿未处理（保持原判）

| 项 | 结论 |
| --- | --- |
| 强平监控 `Q_max` 跨档未验证 | 减仓路径每轮用交易所 `maintenance_margin` 重算 `r`，减仓后降档 → 误差方向保守；单步 ≤50% + 30s 冷却 + 下轮复核。开仓侧的 `liq_maintenance_rate_assumed` 已由 §2.4 的自检告警兜住（跨档那天你会被通知，而不是静默偏乐观）。真实跨档仓位的 `Q_max` 实测仍需等账户规模或 Testnet 堆名义价值过 100 万 |
| `margin_auto_reduce` 默认关闭 | **已改为默认开启**（见 §2.5），默认值与已有安装由模型默认 + 数据迁移覆盖 |
