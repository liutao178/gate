# Gate AI Trader · 防爆仓专项（v1.0.9 章节稿）

**版本：v1.0.9-draft.2**
**日期：2026-12-07（draft.2 按 Testnet 实测对齐 §23.2 公式与 §23.3 阈值）**
**依据：`Functional-Spec-v1.0.8.md` 代码实况核对 + Gate USDT 永续接口字段 + Testnet 实测（见 §23.2 各表）**
**定位：本稿是 `Gate-v1.0.9` 的第 23 章（新增），可直接并入主 PRD；同时修正 v1.0.8 说明书中的 3 处矛盾。**

---

## 23.0 问题陈述

v1.0.8 的风控能回答"这笔单该不该开"，但回答不了"我现在离爆仓还有多远"。

现状（代码事实）：

| 已有 | 缺失 |
| --- | --- |
| 杠杆上限、敞口上限、单仓位上限 | **强平价计算**（全系统无此字段） |
| 保证金率分级（warn 300% / reduce 150%） | **距强平距离监控**（无 `distance_pct`） |
| 自动降仓（`margin_auto_reduce`，**默认关**） | **秒级检查**（保证金只在 60s 对账时读） |
| 回撤/未实现亏损熔断（只禁开仓） | **强制减仓/平仓阶梯**（<1.2 倍维持保证金无动作） |
| 强平/ADL 事后识别（G-02） | **事前预防**（只能事后告诉你"已经爆了"） |

**目标**：任何时刻，系统都能用 1 秒级精度回答三个问题——
1. 每个持仓离强平还有多少百分比？
2. 账户整体保证金率是多少？
3. 触发阈值时，自动做什么、做多少、什么时候停？

---

## 23.1 数据模型增补

### 23.1.1 `positions` 新增列

| 列 | 类型 | 说明 |
| --- | --- | --- |
| `liq_price` | NUMERIC(18,8) | 交易所返回的强平价；`0` 表示"可达价格范围内无强平价"（见 §23.2.1） |
| `liq_price_source` | TEXT | `EXCHANGE` / `FORMULA`（仅在交易所字段缺失时用公式） |
| `liq_price_at` | DATETIME | 该值的采集时间 |
| `margin_mode` | TEXT | `cross` / `isolated`（由 `pos_margin_mode` 映射，见 §23.1.4） |
| `margin` | NUMERIC(18,8) | 逐仓仓位自己的保证金（`positions[].margin`），全仓时不用 |
| `maintenance_margin` | NUMERIC(18,8) | 该仓位的维持保证金（`positions[].maintenance_margin`），是 §23.2 公式里 `r` 的来源 |

### 23.1.2 新表 `margin_snapshots`

```
id, ts, equity, available, total_margin, maintenance_margin,
margin_ratio, unrealized_pnl, min_liq_distance_pct, worst_position_id,
source(PUSH/REST/BOOT), created_at
```

保留 7 天，供复盘"当时离爆仓多远"。

### 23.1.3 新表 `liq_events`

```
id, position_id, symbol, kind(ADL/LIQUIDATION), ts,
liq_price, mark_price, equity_before, action(EMERGENCY_REDUCE/EMERGENCY_FLATTEN/EXCHANGE_LIQ),
audit_id
```

### 23.1.4 已知代码缺陷（须在实现时修正，已在 Testnet 确认）

- `GateClient.get_positions` 曾用 `cross_leverage_limit` 启发式判断保证金模式，把逐仓仓位误判成全仓。已修为优先读 `pos_margin_mode`，回归测试见 `tests/unit/test_position_mode_and_liq.py`。**已写入数据库的历史仓位需要核对。**

---

## 23.2 强平价计算（正式版）

### 23.2.1 来源与语义

**来源优先级**：

1. 交易所返回的 `liq_price`（Gate `GET /futures/usdt/positions`）→ `liq_price_source=EXCHANGE`，**默认来源**。
2. 字段缺失（键不存在 / `None` / 非数值）时，按 §23.2.3 / §23.2.4 的公式计算 → `liq_price_source=FORMULA`。
3. 公式与交易所值都有时，两者应吻合（见实测表）；偏差超过 0.1% 记 P1 告警，不自动采用任何一方。

**语义（Testnet 实测确认）**：

| 交易所返回 | 含义 | 系统处理 |
| --- | --- | --- |
| 非零数值 | 有强平价 | 按距离计算 |
| `0` | **在可达价格范围内没有强平价**（余额充足、仓位相对小时出现，公式结果为负数或远超价格区间） | `liq_distance` 视为"很远"，**不得**套用 `treat_as_danger` |
| 缺失 / `None` / 非数值 | 未知 | `liq_distance = UNKNOWN`，前端显示"—"，按 `liq_unknown_policy`（默认 `treat_as_danger`）处理，禁开仓 + 告警 |

### 23.2.2 符号与口径

- `E` = 开仓均价（`entry_price`），`Q` = 数量 × 合约乘数（BTC_USDT 乘数 0.0001，ETH_USDT 乘数 0.01），`mark` = 标记价。
- `r` = 生效维持保证金率 = `maintenance_margin / (Q × mark)`。**Testnet 实测约 0.475%**（与合约、仓位方向无关，本次两档样本一致）。
- **禁止使用 `positions[].maintenance_rate` 字段**：逐仓实测为 0.083，全仓为 0.01，都不是生效的强平维持率，代入公式会偏差约 8.6%。
- 公式忽略手续费；交易所值优先。

### 23.2.3 逐仓（isolated）

每个逐仓仓位只用自己的保证金 `M`（`positions[].margin`），与其他仓位、账户余额无关。

```
多头: liq = (E × Q − M) / (Q × (1 − r))
空头: liq = (E × Q + M) / (Q × (1 + r))
```

推导（多头）：`M + (P − E)·Q = P·Q·r`，解出 `P`。空头同理。

**Testnet 实测（2026-12-07）**

| 场景 | 结果 | 脚本 |
| --- | --- | --- |
| BTC_USDT 多头（10x 逐仓） | 公式与交易所 `liq_price` 误差 ≤ 0.001% | `testnet_liq_probe.py` |
| BTC_USDT 空头 629 张 + ETH_USDT 多头 202 张（均 10x 逐仓） | 12/12 项通过，公式误差 ≤ 0.001% | `testnet_isolated_short_probe.py` |

- **逐仓仓位互不影响**：平掉其中一个逐仓仓位，另一个仓位的强平价不变。
- **逐仓减仓不拉开强平距离**：2 张减到 1 张后，`margin` 按比例释放，杠杆不变，`liq_price` 不变。因此逐仓的处置动作不能用"减仓"（见 §23.6.2）。

**不推荐的简化式**（仅用于手算，忽略 `M` 与 `E·Q/L` 的差异，会有可见偏差）：

```
多头: liq = E × (1 − 1/L) / (1 − r)      空头: liq = E × (1 + 1/L) / (1 + r)
```

### 23.2.4 全仓（cross）

全仓多个仓位共享账户余额，强平价由账户级权益决定。**单仓公式在有其他仓位时不成立**（有明显偏差），必须使用下面的通用公式。

```
free = accounts.total + Σ_{其他仓位 O} (unrealised_pnl_O − maintenance_margin_O)
多头: liq_X = (E_X × Q_X − free) / (Q_X × (1 − r_X))
空头: liq_X = (E_X × Q_X + free) / (Q_X × (1 + r_X))
r_X  = maintenance_margin_X / (Q_X × mark_X)
```

- `accounts.total` 是钱包余额，不含未实现盈亏；其他仓位的浮盈计入、维持保证金扣除。
- 只有一个仓位时 `free = accounts.total`，退化为单仓公式。
- 公式假设其他仓位价格不变（只解 X 的强平价）。

**Testnet 实测**

| 场景 | 结果 | 脚本 |
| --- | --- | --- |
| 单仓多头 0.2 BTC（50x 开仓后减仓测试） | 公式 `liq = 42857.94`，与交易所一致（误差 ≤ 0.001%） | `testnet_cross_probe.py`（9/9） |
| 同一仓位减到 0.1 BTC | 交易所强平价远离标记价，方向与公式一致，误差 ≤ 0.001% | 同上 |
| 双仓多头 BTC 631 张 + ETH 202 张 | 通用公式与交易所一致（误差 ≤ 0.001%） | `testnet_multi_cross_probe.py`（9/9） |
| 多空混合 BTC 多 631 张 + ETH 空 202 张 | 通用公式与交易所一致（误差 ≤ 0.001%） | `testnet_short_mixed_probe.py`（8/8） |

- **单仓公式在有其他仓位时不成立**：双仓测试中，若只用单仓公式会有明显偏差，所以必须用通用公式。
- **全仓减仓能拉开强平距离**：0.2 BTC 减到 0.1 BTC 时，公式预测强平价 37858.20（距标记价约 20.5%，当前为约 10%）。这与逐仓相反，见 §23.6.2。
- **平掉另一个全仓腿，不会让本仓位更危险**：平掉后被释放的维持保证金归还给本仓位，已实现盈亏进入 `total`，所以本仓位的强平价远离标记价。`testnet_close_other_probe.py` 实测：BTC 多头 + ETH 多头，平掉 ETH 后 BTC room 11.607% → 11.927%；BTC 多头 + ETH 空头，平掉 ETH 后 11.627% → 11.943%；两种情况公式与交易所一致（差 0.0000%）。见 §23.6.1。（本稿早期版本曾写成"平掉盈利仓会让其他仓位更危险"，这是错的，已更正。）
- **全仓与逐仓同一账户（已实测，`testnet_mixed_margin_probe.py`，9/9）**：逐仓仓位的保证金锁在 `accounts.total` 里，全仓仓位用不到，所以全仓的 `free` 要再减去所有逐仓仓位的 `margin`：

  ```
  free = accounts.total + Σ_{其他全仓 O}(upl_O − mm_O) − Σ_{逐仓 I} margin_I
  ```

  BTC 全仓多头 630 张 + ETH 逐仓 10x 多头 22 张：只减逐仓保证金时公式与交易所一致（**差 0.0000%**）；不减（即只用 `total`）时强平价偏差 **1.14%–1.17%**，方向是偏乐观（以为离强平更远），会让监控漏报、`Q_max` 偏大。把逐仓仓位的浮盈也加进去反而略差（0.0008%–0.0009%），所以逐仓浮盈**不计入**。逐仓仓位自身的强平价不受全仓腿影响（1343.12 → 1343.12、1342.35 → 1342.35）。已据此修正 `liq_guard.cross_equity`（原实现未扣逐仓保证金）。
- `positions[].maintenance_rate` 在全仓下实测为 0.01，同样不用。
- 测试余额约 995 USDT；余额更大时强平价会更远，同样按"0 = 远离"处理。

### 23.2.5 距强平距离（room）

```
room = |mark − liq| / mark          # 只看数值，方向由仓位决定
多头: room = (mark − liq) / mark
空头: room = (liq − mark) / mark
```

- `mark` 取标记价，与交易所强平口径一致。
- 每次 WS 标记价更新、持仓推送、对账时重算。
- `liq = 0`（远离）时 `room` 记为 `+∞`，不触发任何等级。

### 23.2.6 参考样例（简化式，mmr=0.5%，忽略手续费，仅用于理解量级）

| 杠杆 | 开仓价 | 强平价（多头） | 距现价 |
| --- | --- | --- | --- |
| 5x | 100 | 80.40 | 19.60% |
| 10x | 100 | 90.45 | 9.55% |
| 20x | 100 | 95.48 | 4.52% |
| 50x | 100 | 98.49 | 1.51% |

> **关键结论**：`max_stop_distance_pct=5%` 在 20x 时**大于爆仓距离**（4.52%），止损还没触发就会被强平。这是当前配置下最真实的系统性风险，由 §23.5 规则 20 拦截。

---

## 23.3 分级阈值与动作（正式版）

### 23.3.1 主指标：距强平距离（两种模式统一）

每个仓位独立计算 `room`（§23.2.5），取账户内**最小的 room** 作为账户的 `min_room`，驱动分级。阈值对逐仓和全仓相同。

| 级别 | 触发（`min_room`） | 动作 | 告警 |
| --- | --- | --- | --- |
| `NORMAL` | `> 10%` | 无 | — |
| `WATCH` | `≤ 10%` | 无动作，指标变黄 | P2 |
| `WARN` | `≤ 5%` | **禁止新开仓**（`LIQ_LIMIT`） | P1 `LIQ_WARN` |
| `CRITICAL` | `≤ 3%` | 处置（见 §23.6.2）+ 禁开 | P0 `LIQ_CRITICAL` |
| `FLATTEN` | `≤ 1.5%` | **强制全平**该仓位 | P0 `LIQ_FLATTEN` |

**升级规则**：同一仓位在同一级别停留超过 `liq_escalate_sec`（默认 30s）且 `room` 继续变小 → 升一级（WARN→CRITICAL→FLATTEN），每级最多执行一次，升级总次数 ≤ 3。

**降级规则**：`room` 回到上一级区间并稳定 `liq_deescalate_sec`（默认 120s）→ 降一级，不撤销已执行的动作。

### 23.3.2 账户保证金率：只告警，不驱动动作

保证金率 `margin_ratio = equity / maintenance_margin_total` 仍然计算、展示、告警，但**不作为减仓或平仓的触发条件**。原因（Testnet 实测）：

同一个账户、同一张 BTC 仓位，`margin_ratio` 对应的强平距离随仓位规模和余额变化很大：

| 账户级 `margin_ratio` | 对应的 `room`（该仓位） | 说明 |
| --- | --- | --- |
| 21.95（标记价附近） | 10% | 正常 |
| 11.48 | 5% | |
| 7.29 | 3% | |
| 4.14 | 1.5% | |
| 3.0 | **0.95%** | 固定阈值 3.0 在此账户几乎等于强平 |
| 1.5 | **0.24%** | |

- 固定阈值 `3.0 / 2.0 / 1.5 / 1.2` 在这个账户里只剩不到 1% 的价格缓冲，等于"强平前一刻才告警"，所以**不能**作为动作的依据。
- 不同余额、不同仓位规模下，同一个 `margin_ratio` 对应的距离不同，阈值无法统一。
- 因此：`margin_ratio` 只用于账户级告警（见 §23.9）和展示。

### 23.3.3 动作表（按模式区分）

§23.3.1 的级别相同，**动作**按模式不同：

| 级别 | 全仓（cross） | 逐仓（isolated） |
| --- | --- | --- |
| `WATCH` | 无 | 无 |
| `WARN` | 禁止新开仓 | 禁止新开仓 |
| `CRITICAL` | **减仓到目标距离**：减仓量由 §23.6.2 的 Q_max 公式算出，单次不超过 50% | **全平该仓位**（默认）；补充保证金接口实现并验证后可改为补保证金（§23.6.2） |
| `FLATTEN` | 全平该仓位 | 全平该仓位 |

**为什么逐仓 CRITICAL 不减仓**：Testnet 确认逐仓减仓不改变强平价（§23.2.3），减仓只是降低敞口，不能解决"距离太近"的问题。

### 23.3.4 与现有机制的关系

| 现有 | 本稿处理 |
| --- | --- |
| `margin_ratio_warn=3.0` | **改为仅告警**，不驱动 `WATCH` 动作 |
| `margin_ratio_reduce=1.5`（`evaluate_margin` 的 REDUCE 状态 → `reduce_for_margin`） | **已改（E1）**：REDUCE 状态只告警并禁止开仓（`MARGIN_LIMIT`），**不再触发减仓**；减仓 / 全平由 `liq_guard` 按 §23.3.1 的 `min_room` 驱动 |
| `reduce_for_margin` 选仓 = 名义最大 | **已改（E2）**：`liq_guard.choose_target`，按 §23.6.1 的"平掉后剩余 `min_room` 最大" |
| `reduce_for_margin` 减仓 = 固定 50%，冷却 60s | **已改（E2）**：全仓按 §23.6.2 的 Q_max 算量（上限 `margin_reduce_ratio`，默认 50%），逐仓 CRITICAL 全平，冷却 30s；旧函数已删除 |
| `margin_auto_reduce=false` | **保持默认关**：关闭时只发 `LIQ_ACTION_PENDING` P0 告警并带上计划减仓量，不下单；待 §23.11 第 1 步 Testnet 观察期结束后再由产品决策开启 |
| 回撤/未实现亏损熔断 | 只禁开仓不变；**新增**：触发时同时计算 `min_room`，若 `≤ 5%` 直接进 `WARN`（**未实现**） |
| 对账 60s 读保证金 | 保留为兜底；**已新增**独立监控 `_liq_loop`（默认 5s，REST；1s + WS 见 §23.4，未实现） |
| 开仓前强平距离校验（§23.5 规则 19 / 20） | **已实现**（逐仓闭式公式，见 §23.5 末尾"实现说明"）；另有 WARN 及以上禁止新开仓（`LIQ_LIMIT`，由 `bus.liq_level` 驱动） |

---

## 23.4 监控实现

### 23.4.1 新增任务 `margin_monitor`

> **实现状态（2026-12-07）**：已实现为 `trading_orchestrator._liq_loop`（调 `liq_guard.evaluate`）。与下表设计的差异：周期用 `liq_monitor_interval_sec`（默认 5 秒，可调 1–60），不是 `margin_monitor_interval_ms = 1000`；仓位和权益每轮都从 REST（`positions` + `accounts`）重读，**没有**用私有 WS 推送、行情频道标记价和权益缓存，所以也没有"行情过期缓冲 `stale_price_buffer_pct`"——强平价和标记价都取交易所同一次返回的值，不存在两个数据源的时间差。不做 WS 的理由：REST 每轮仅 2 次请求，1 秒档位也远低于限频，而 WS 引入断线、补偿和字段核对（WS positions 字段未核对）的额外复杂度，收益只是把发现延迟从秒级降到亚秒级。**监控失败（已实现）**：单次失败只写日志；连续 3 次失败（`_liq_tick`）发 P0 `MARGIN_MONITOR_ERROR`，并把 `bus.liq_level` 置为 `WARN`（看不见风险时按保守处理：`LIQ_LIMIT` 禁止新开仓），第一次成功后自动恢复（`_liq_monitor_failure_is_loud_and_fails_safe`）。下表"失败：回退到对账周期检查"这一行没有做——对账周期不检查强平距离，回退没有意义。

| 项 | 值 |
| --- | --- |
| 周期 | `margin_monitor_interval_ms`（默认 **1000**） |
| 标记价源 | **行情频道（ticker/mark）**，不依赖 `positions` 推送里的标记价字段（WS `positions` 字段是否含 `mark_price` 待 `testnet_liq_probe.py` 输出核对后确认） |
| 仓位源 | 私有 WS `positions` 推送（`liq_price`、`maintenance_margin`、`margin`）；WS 断则 REST `positions` 每 3s |
| 权益源 | 内存缓存，`equity_snapshot_refresh_sec`（默认 5s）由 REST `accounts` 刷新；WS 成交流更新未实现盈亏 |
| 行情过期 | 标记价超过 `max_market_data_age_ms` → 沿用最后价但**按最坏方向加 `stale_price_buffer_pct`（0.3%）缓冲**，并发 P1 `LIQ_PRICE_STALE` |
| 执行 | 只读计算 + 触发事件；**实际下单仍走 GateClient 写队列（保护性优先）** |
| 失败 | 任何异常 → 不静默：`MARGIN_MONITOR_ERROR` P0，并回退到"对账周期检查" |

### 23.4.2 为什么必须是独立任务

现有保证金检查挂在 `reconcile`（30–300s）。`room` 从 10% 走到 1.5% 可能只需几秒（插针、大额清算）。在一次几十秒的急跌里，60s 周期最多只检查 1 次。1s 独立监控把检查频率提高 60 倍，但它只缩短**发现时间**：从判定到成交仍有下单延迟，所以 WARN 线必须留出足够余量，不能把 FLATTEN 当作兜底。

### 23.4.3 幂等

- 每个 `(position_id, level, window_id)` 只执行一次动作；
- 动作走 `order_intents` + `reduceOnly` + 独立的 `liq-guard` 幂等键；
- 重启后从 `liq_events` 恢复"已执行到哪一级"，不重复减仓。

---

## 23.5 开仓前校验（新增两条硬规则）

在 `RiskGuard.evaluate_open` **第 18 步之后**追加：

```
19. 预估强平距离（按保证金模式）
    逐仓: M_proj = E × Q / L_target（忽略手续费）
          liq_proj = (E × Q − M_proj) / (Q × (1 − r))        # 空头用 (E·Q + M_proj)/(Q·(1+r))
    全仓: equity = free + upl_X（新开仓 upl_X = 0），free 定义见 §23.2.4
          多头 Q_max = equity / (mark − P_t × (1 − r))，P_t = mark × (1 − min_liq_distance_pct)
          空头 Q_max = equity / (P_t × (1 + r) − mark)，P_t = mark × (1 + min_liq_distance_pct)
          要求 Q_total_after ≤ Q_max，即开仓后 room ≥ min_liq_distance_pct
          （只对该合约的 Q 解，其他仓位按当前 free 计入）
    room_projected = |E − liq_proj| / E
    if room_projected < min_liq_distance_pct(默认 8%):
        reject LIQ_TOO_CLOSE

20. 止损必须在强平之前
    if stop_distance > stop_to_liq_ratio_max(默认 0.5) × room_projected:
        reject STOP_BEYOND_LIQ
        # 或自动降杠杆后重算；降杠杆后仍不满足则拒单
```

**行为说明**：

- 规则 19 防止"开仓即接近爆仓"（高杠杆 + 大仓位）；
- 规则 20 防止"止损形同虚设"（20x + 5% 止损 = 必然先爆仓）；
- 两条规则对**加仓**同样生效——加仓后按合并仓位重算。
- 全仓用 `Q_max` 公式（§23.6.2 同一公式）做开仓前的精确判断，不需要近似。

**拒绝码**

| 码 | 含义 |
| --- | --- |
| `LIQ_TOO_CLOSE` | 预估强平距离 < 8% |
| `STOP_BEYOND_LIQ` | 止损距离 > 0.5 × 预估强平距离 |
| `LIQ_LIMIT` | 当前处于 WARN 及以上 |
| `LIQ_PRICE_UNKNOWN` | 字段缺失（非 `0`），`treat_as_danger` 生效 |

**实现说明（`RiskGuard` 8g，`liq_guard.projected_isolated_liq / projected_room`）**

- 下单路径 `trading_orchestrator` 先调 `gate_client.set_leverage`，该接口只发 `leverage`，Gate 因此把仓位建成**逐仓**。所以开仓前估算只需要逐仓公式：`liq = E·(1 − 1/L)/(1 − r)`（多）/ `E·(1 + 1/L)/(1 + r)`（空），**与数量 Q 无关**，规则 19 实际等价于杠杆上限校验；全仓的 `Q_max` 分支在当前下单路径不会走到，未实现。
- `r` 取配置 `liq_maintenance_rate_assumed`（默认 0.5%，略高于 Testnet BTC_USDT 实测 0.475%，偏保守）。
- Testnet 实测（`testnet_open_check_probe.py`，BTC_USDT，真实 `set_leverage` + 市价单，多 / 空 × 5x/10x/20x 共 6 个组合：5 个完整通过（多 10x/20x、空 5x/10x/20x）；多 5x 两次都没开成（先是保证金不足，调小数量后又遇 `MARKET_PRICE_TOO_DEVIATED`），**未验证**，不是公式失败）：用仓位自身的 `r_eff = mm/(Q·mark)` 代入，估算强平价与交易所偏差 0.075%–0.083%，且方向一致：估算比交易所更接近入场价（更保守）；用假设 `r = 0.5%` 时同样偏保守。多头 10x 估算 room 9.55%，20x 4.52%；空头 10x 9.45%，20x 4.48%。
- 相对于入场价 `E`（不是标记价）计算 room；手续费与资金费未计入（上面 0.08% 偏差大概率来自交易所的手续费预留，未单独验证）。
- 默认值：`min_liq_distance_pct = 0.08`，`stop_to_liq_ratio_max = 0.5`。在这组默认值下，逐仓约 **≥ 12x 会被 LIQ_TOO_CLOSE 拒绝**，10x 时止损距离超过约 4.8% 会被 `STOP_BEYOND_LIQ` 拒绝（`max_stop_distance_pct` 默认 5%）。`min_liq_distance_pct = 0` 关闭这两条校验。**所有执行模式（含 DRY_RUN）都校验**，使模拟结果与实盘一致。
- **自动降杠杆（已实现，`liq_auto_lower_leverage`，默认开）**：规则 19 / 20 不通过时，不直接拒单，而是求最大可行杠杆再下单。要求 `room ≥ need`，`need = max(min_liq_distance_pct, 止损距离 / stop_to_liq_ratio_max)`；多头 `1/L ≥ 1 − (1 − need)(1 − r)`，空头 `1/L ≥ (1 + need)(1 + r) − 1`（`liq_guard.max_leverage_for_room`），向下取整数杠杆；降到 1x 仍不满足才拒单（`LIQ_TOO_CLOSE` / `STOP_BEYOND_LIQ`）。仓位数量由风险预算按止损距离算出，**与杠杆无关**，降杠杆只会多占保证金（可用余额不足时由交易所拒单，安全失败）。`RiskDecision.leverage` 返回实际杠杆，`set_leverage`、`Position.leverage`、`protection_json` 都用它，`stage["leverage_lowered"]` 记录前后值。例：20x 多头 2% 止损 → 11x；10x 多头 5% 止损 → 9x；20x 空头 2% 止损 → 11x。
- 加仓按合并仓位重算：当前下单路径没有加仓，不适用。
- 本地 `Position.pos_margin_mode` 以前取合约元数据默认值 `cross`，与实际（`set_leverage` ⇒ 逐仓）不符；现在开仓时固定记为 `isolated`。历史记录里的旧值不改，监控以交易所返回的模式为准。
- **维持保证金率 `r` 与风险限额档位（Testnet 公共接口 `risk_limit_tiers` 实测）**：BTC_USDT 第 1 档风险限额 100 万 USDT，`maintenance_rate = 0.4%`；第 2 档 150 万 → 0.45%，第 3 档 200 万 → 0.5%，第 4 档 250 万 → 0.7%，第 7 档 500 万 → 1.0%。ETH_USDT 第 1 档 20 万 USDT → 0.4%，每档递增约 0.01%。观测到的 `r_eff = mm/(Q·mark) = 0.475%` 正好等于 **档位 `maintenance_rate` 0.4% + 0.075%**（推测为手续费预留，与上面 0.075%–0.083% 的偏差同量级，未单独验证）。结论：名义价值在第 1 档内（BTC 100 万 / ETH 20 万 USDT）时 `r_eff ≈ 0.475%`，默认假设 0.5% 已覆盖；仓位跨档后 `r` 会变大（BTC 第 3 档 ≈ 0.575%，第 7 档 ≈ 1.075%），这时 `liq_maintenance_rate_assumed` 应相应调高。监控路径不受影响（直接取交易所的 `liq_price` 和 `maintenance_margin`）。本账户规模远小于第 1 档上限，跨档行为没有实测。

---

## 23.6 强制处置（减仓 / 全平）

### 23.6.1 选谁

**候选仓位**：所有 `room ≤ WARN 阈值` 的仓位。

**排序**：对每个候选仓位，**模拟"平掉它之后"账户剩余仓位的 `min_room`**，取使 `min_room` 最大的那个。

理由与性质（Testnet 实测，见 §23.2.4）：平掉任何一个全仓腿，都会把它占用的维持保证金释放给其余全仓仓位，所以其余仓位的 `room` 只会变大、不会变小。因此"平掉后剩余 `min_room` 最大"的选法，实际上等价于优先处置最危险、且占用维持保证金最多的那条腿。模拟计算直接用 §23.2.3 / §23.2.4 的公式（`simulate_remove`），不需要真的下单；逐仓仓位的 `room` 不受影响，直接取交易所值。

### 23.6.2 减多少

**全仓（cross）**：目标距离 `d_t`（默认 **6%**，必须高于 WARN 线 5%：目标等于 WARN 线时，减仓后 room 只有 4.8%–5.0%，仍落在 WARN，继续禁止开仓，标记价稍有漂移就会再次触发处置）。

```
equity = free + upl_X                           # 本仓位视角的权益（单仓：accounts.total + 未实现盈亏）
多头:  P_t = mark × (1 − d_t)                   # 强平价需要落在这里或更远
       Q_max = equity / (mark − P_t × (1 − r))  # 满足 room ≥ d_t 的最大数量
空头:  P_t = mark × (1 + d_t)
       Q_max = equity / (P_t × (1 + r) − mark)
reduction = max(0, min(50%, 1 − Q_max / Q))     # 单次上限 50%；实际下单张数向下取整保留 floor(Q_max / 乘数)
```

- **推导要点**：减仓会把被平掉部分的盈亏计入 `total`，所以 `total` 不是常数。代入强平公式后入场价 `E` 被消掉，只剩 `mark` 和 `equity`。**不能**用"`free / (E − P_t(1−r))`"这种以 `E` 为基准、`free` 视为不变的写法：仓位有浮亏时会高估 `Q_max`（实测空头高估约 0.5%，多头约 0.25%）。
- `r = maintenance_margin / (Q × mark)`，在 BTC_USDT 当前档位下，减仓前后相同（0.475%）。如果合约的风险限额分档变化，减仓后 `r` 会变，需要用减仓后的 `r` 再核对一次。
- 减仓以市价成交，实际成交价与计算用的 `mark` 有漂移，会使减仓后的强平价偏离 `P_t`（实测偏差约 0.05%）。这个偏差远小于 CRITICAL（3%）与目标之间的间距，不需要额外缓冲；但目标要高于 WARN 线（见上）。
- 减仓后必须重读仓位、重算 `room`（§23.6.3 第 4 步）。

**Testnet 验证（`testnet_qmax_probe.py`，BTC_USDT 全仓单仓，先开到 room ≈ 3%，再按 `Q_max(5%)` 减仓）**

| 方向 | 减仓前 room | 保留张数 | 减仓后交易所 room | 交易所 liq vs 目标 P_t | 公式 vs 交易所 liq |
| --- | --- | --- | --- | --- | --- |
| 多头 | 2.93% | 3201（Q_max = 0.3202 BTC） | 4.96%（按定仓时标记价） | 45496.36 vs 45475.36（+0.046%，更安全） | 差 0.0000% |
| 空头 | 2.91% | 2793（Q_max = 0.2794 BTC） | 4.95%（按定仓时标记价） | 50274.34 vs 50297.62（−0.046%，更安全） | 差 0.0000% |

32/32 项通过。第一次试验用的是以 `E` 为基准的旧公式，空头减仓后 room 只有 4.745%（标记价同时漂移了 0.12%），据此发现并修正了上面的推导错误。

**双仓全仓验证（`testnet_qmax_multi_probe.py`，ETH 多头作为另一仓位，对 BTC 仓位按 `Q_max(5%)` 减仓，`free = total + upl_ETH − mm_ETH`）**

| BTC 方向 | BTC 减仓前 room | 保留张数 | BTC 减仓后 room（按定仓时标记价） | 交易所 liq vs 目标 P_t | BTC / ETH 通用公式 vs 交易所 |
| --- | --- | --- | --- | --- | --- |
| 多头 | 2.87% | 1079（Q_max = 0.1079 BTC） | 4.94% | 45725.94 vs 45698.22（+0.061%，更安全） | 0.0000% / 0.0000% |
| 空头 | 2.98% | 1046（Q_max = 0.1047 BTC） | 4.98% | 50469.26 vs 50478.77（−0.019%，更安全） | 0.0000% / 0.0003% |

28/28 项通过。减仓前，双仓下 BTC 的通用公式与交易所强平价一致（差 0.0000%）；减仓 BTC 之后，ETH 一侧的强平价也按通用公式变化，与交易所一致。

**端到端验证（`testnet_liq_guard_e2e.py`：真实 Testnet 仓位，`liq_guard.evaluate()` 读取真实 `get_positions`，本地为内存库）**

| 场景 | 结果 |
| --- | --- |
| A 全仓多头，room 2.88%（CRITICAL），目标 6% | 自动减仓 1250 → 647 张；交易所 room 6.04%；本地数量 647 与交易所一致，本地仓位仍 OPEN |
| B 全仓多头 room 3.13%，FLATTEN 线调到 4%（50x 全仓正常行情下达不到 1.5%） | 全平；交易所无仓位；本地仓位 CLOSED |
| C 逐仓 30x 多头 room 2.93%，CRITICAL 线调到 3.5% | **直接全平**（不做部分减仓）；交易所无仓位；本地 CLOSED |
| D 全仓 CRITICAL，`margin_auto_reduce` 关闭 | 不下单，仅发 `LIQ_ACTION_PENDING` P0 告警（带计划减仓量）；交易所仓位不变 |
| E 全仓 CRITICAL，本地没有对应 OPEN 记录 | 直接对交易所减仓 869 → 453 张，room 6.01%；P0 告警注明"本地无对应仓位" |
| F 全仓 CRITICAL，本地记录只有交易所的 25% | `LIQ_LOCAL_DRIFT` 告警；本地记录全平（214 张），不足部分直接对交易所减 199 张；room → 5.91%；本地 CLOSED |

A–D 26/26 项通过；E、F 12/12 项通过。

**逐仓（isolated）**：**不减仓**（减仓不改变强平价，§23.2.3）。CRITICAL 默认全平该仓位。

**逐仓补保证金（待实现，未实测）**：若实现补保证金接口，所需增量为：

```
多头: ΔM = max(0, E·Q − P_t·Q·(1 − r) − M)
空头: ΔM = max(0, P_t·Q·(1 + r) − E·Q − M)
```

实现前不得作为默认动作，见 §23.14。

### 23.6.3 怎么执行

| 步骤 | 动作 |
| --- | --- |
| 1 | 冻结该 symbol 新开仓 |
| 2 | 写 `liq_events(action=EMERGENCY_REDUCE 或 EMERGENCY_FLATTEN)` + 审计 |
| 3 | `reduceOnly` 市价 IOC，走保护性优先队列 |
| 4 | 成交后重算 `room`；仍触级 → 冷却 30s 后再评估 |
| 5 | 执行失败（滑点/拒单/网络）→ 重试 2 次 → 仍失败 → P0 + `RECONCILIATION_REQUIRED` |
| 6 | 同一 symbol 已有平仓锁（`close_intent_locks`）时排队，不并发 |

**全平（FLATTEN）**：`reduceOnly` 市价全平 + 撤销该仓位所有条件单 + 策略置 `PAUSED` + P0。

### 23.6.4 与止损的关系

- 若止损已在执行中（`CLOSING`），**跳过**强平动作，避免重复下单；
- 若止损失败置 `RECONCILIATION_REQUIRED`，强平动作**仍然执行**（双保险）。

---

## 23.7 强平/ADL 事后处理

| 事件 | 动作 |
| --- | --- |
| 交易所强平 | `liq_events(kind=LIQUIDATION)` + P0 `LIQUIDATION_EVENT` + 策略 PAUSED + 日报置顶 |
| ADL | 同上，`kind=ADL`，P0 |
| 强平后仍有残留条件单 | 立即撤销（复用 `cancel_residual_protection`） |
| 强平导致权益跳变 | 重置 `equity_peak_usdt`（避免回撤指标误判）+ 校验 `account_equity_usdt` |

---

## 23.8 参数表（v1.0.9 新增）

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| （前端） | — | 「系统设置」页新增"强平距离防护"卡片，可编辑上面 `liq_*` 阈值；后端保存时校验 `watch > warn > critical > flatten` 且 `target > warn`（`test_p0_fixes._liq_settings_validate_ordering`） |
| `liq_monitor_interval_sec` | 5 | 独立监控周期（**已实现**：REST 轮询 `positions` + `accounts`，可调到 1–60 秒；每轮 2 次 REST，1 秒档位远低于 Gate 的限频；设计目标"WS 推送"未做，见 §23.4 说明） |
| `equity_snapshot_refresh_sec` | 5 | 权益刷新 |
| `liq_watch_distance_pct` | 0.10 | WATCH（主指标 `min_room`） |
| `liq_warn_distance_pct` | 0.05 | WARN（禁开仓） |
| `liq_critical_distance_pct` | 0.03 | CRITICAL（全仓减仓 / 逐仓全平） |
| `liq_flatten_distance_pct` | 0.015 | FLATTEN（全平） |
| `liq_target_distance_pct` | 0.06 | 全仓 CRITICAL 减仓的目标距离 `d_t`（须高于 `liq_warn_distance_pct`） |
| `liq_escalate_sec` | 30 | 同级停留升级 |
| `liq_deescalate_sec` | 120 | 降级稳定期 |
| `min_liq_distance_pct` | 0.08 | 开仓最低预估距离（§23.5 规则 19，**已实现**；0 = 关闭规则 19/20） |
| `stop_to_liq_ratio_max` | 0.5 | 止损距离/强平距离上限（§23.5 规则 20，**已实现**） |
| `liq_maintenance_rate_assumed` | 0.005 | 开仓前估算用的维持保证金率（新增，偏保守；仓位跨风险限额档位时需调高，见 §23.5 实现说明） |
| `liq_auto_lower_leverage` | true | 规则 19 / 20 不通过时自动降杠杆再下单（新增） |
| `margin_ratio_warn` | 3.0 | **仅告警**，不驱动动作（§23.3.2） |
| `margin_auto_reduce` | false | 自动处置总开关；默认关，待 Testnet 验证后再开 |
| `liq_reduce_max_step_pct` | 0.5 | 全仓单次减仓上限（**实现中复用既有配置项 `margin_reduce_ratio`**） |
| `liq_reduce_cooldown_sec` | 30 | 减仓冷却（已实现，进程内计时） |
| `liq_reduce_max_attempts` | 3 | 升级前最多尝试 |
| `liq_unknown_policy` | treat_as_danger | 仅在 `liq_price` 字段缺失时生效（`0` 不适用） |
| `stale_price_buffer_pct` | 0.003 | 行情过期时的保守缓冲 |

---

## 23.9 告警与指标

### 23.9.1 告警

| 事件 | 级别 |
| --- | --- |
| `LIQ_WATCH` | P2 |
| `LIQ_WARN` | P1 |
| `LIQ_CRITICAL` | P0 |
| `LIQ_FLATTEN` | P0 |
| `LIQUIDATION_EVENT` / `ADL_EVENT` | P0 |
| `LIQ_PRICE_STALE` | P1 |
| `LIQ_PRICE_UNKNOWN` | P1 |
| `LIQ_FORMULA_MISMATCH`（公式与交易所值偏差 > 0.1%） | P1 |
| `MARGIN_RATIO_LOW`（账户级 `margin_ratio < 3.0`，仅提示） | P2 |
| `MARGIN_MONITOR_ERROR` | P0 |

### 23.9.2 指标（`/api/metrics/margin`）

```
min_room_pct（全账户最危险仓位的 room）
margin_ratio（账户级，仅展示）
worst_position_id / symbol / margin_mode
liq_level（NORMAL/WATCH/WARN/CRITICAL/FLATTEN）
reduce_total / flatten_total / escalate_total
liq_events_24h
monitor_latency_ms（取值到判定耗时）
```

前端：Dashboard 顶栏新增 `LIQ: NORMAL | 8.2% | 2.4x`（等级 | `min_room` | `margin_ratio`），持仓表新增"强平价 / 距强平%"两列（颜色分级）。

---

## 23.10 测试用例（必须全过才允许 LIVE）

| # | 用例 | 通过标准 |
| --- | --- | --- |
| 1 | 逐仓多头 10x，公式 vs 交易所 `liq_price` | 误差 < 0.01%（已在 Testnet 验证） |
| 2 | 逐仓空头 10x，同上 | 误差 < 0.01%（已在 Testnet 验证） |
| 3 | 全仓单仓、双仓、多空混合 | 通用公式误差 < 0.01%（已在 Testnet 验证） |
| 4 | 20x + 5% 止损开仓 | 被 `STOP_BEYOND_LIQ` 拒绝 |
| 5 | 杠杆 50x + 小仓位 | 被 `LIQ_TOO_CLOSE` 拒绝 |
| 6 | 全仓：`room` 5%→3%（急跌模拟） | 30s 内减仓到 `Q_max(5%)`，P0；减仓量 ≤ 50% |
| 7 | 逐仓：`room` 5%→3% | 30s 内**全平**，P0，**不得减仓** |
| 8 | `room` 3%→1.5% | 全仓/逐仓均全平，P0 |
| 9 | 减仓过程中部分成交 | 不重复减仓，重算后继续 |
| 10 | 减仓失败（拒单） | 重试 2 次后 P0 + 对账锁定 |
| 11 | 止损与强平同时触发 | 只下一个平仓单 |
| 12 | 全仓选仓：两个候选仓位，一个近强平且名义大，一个较安全 | 选择前者；且平掉任一腿后其余仓位的 `room` 不变小（`test_liq_guard.py`） |
| 13 | 字段缺失 `liq_price`（非 `0`） | `LIQ_PRICE_UNKNOWN` + 禁开 |
| 14 | `liq_price = 0` | 不触发 `LIQ_PRICE_UNKNOWN`，视为远离 |
| 15 | 行情过期 30s | 缓冲 0.3% 后判定 + P1 |
| 16 | 重启后恢复等级 | 不重复执行已完成的动作 |
| 17 | `margin_auto_reduce=false` | 只告警不动作 |
| 18 | 强平回报 | `LIQUIDATION_EVENT` P0 + 策略 PAUSED |

---

## 23.11 上线顺序（强约束）

```
1. Testnet：用最小仓位把 room 人为压到 5% / 3% / 1.5%，逐级验证动作（全仓减仓量、逐仓全平）
2. 观测 1 周：确认无误触发（误减仓 = 0）、无漏触发
3. LIVE 灰度：仅 BTC_USDT、单策略、`margin_auto_reduce=true`、敞口上限 0.2
4. 两周无 P0 后再放宽敞口
```

**任何阶段出现"该减没减"或"不该减却减了"，回退一级。**

---

## 23.12 同步修正 v1.0.8 说明书的矛盾

| 位置 | 问题 | 修正 |
| --- | --- | --- |
| §20.1 `daily_loss_limit_pct` 行 | 标 ⚠️"依赖未写入 PnL，不触发"，但 G-01 已 ✅ | 改为 ✅ |
| §21.4 第 4 条 | 说"没有总敞口/回撤/保证金率硬线（G-08）"，但 G-08 已 ✅ | 删除该条，替换为"防爆仓专项（§23）" |
| §7.1 | `evaluate_close` 无调用方，但行为已满足 | 注明"结构待重构，行为已由各分支保证" |

---

## 23.13 一句话

**爆仓不是"风控没拦"，而是"离死太近还不知道"。** 本专项的价值不在阈值本身，而在于把"距强平距离"变成系统的一等公民：它出现在持仓表、开仓校验、监控循环和告警里。保证金率只是账户级的参考，不能代替距离。

---

## 23.14 待定项与已知缺口

### 23.14.1 已解决（Testnet 2026-12-07）

| # | 事项 | 结论 |
| --- | --- | --- |
| 1 | 减仓能否拉开强平距离 | **逐仓不能**（`margin` 按比例释放，`liq` 不变）；**全仓能**（0.2 → 0.1 BTC，强平距离由约 10% 拉到约 20%） |
| 2 | 强平价公式 | 逐仓、全仓、空头、多空混合、双仓均与交易所吻合（误差 ≤ 0.001%），见 §23.2 |
| 3 | `positions[].maintenance_rate` 是否可用 | **不可用**（逐仓 0.083、全仓 0.01 均非生效值）；改用 `maintenance_margin / (Q × mark)` |
| 4 | 核对清单（positions 字段） | REST 含 `liq_price / maintenance_rate / mark_price / margin / maintenance_margin / pos_margin_mode`（`verify_gate_fields.py`）；WS positions 字段待 `testnet_liq_probe.py` 输出确认 |
| 5 | 全仓 `liq_price = 0` 的含义 | **远离强平**，不是未知（§23.2.1） |
| 6 | 保证金率阈值是否能驱动动作 | **不能**，阈值换算到距离只有 0.1%–1%，改为仅告警（§23.3.2） |
| 7 | 平掉另一个全仓腿对本仓位的影响 | **只会拉开距离**（释放维持保证金，已实现盈亏进入 `total`）；多头 / 空头对冲两种情形实测一致。选仓规则为"平掉后剩余 `min_room` 最大"（§23.6.1）。早期稿的相反说法已更正 |
| 8 | 全仓 `Q_max(5%)` 减仓公式（单仓 / 双仓，多头 / 空头） | 已验证：减仓后交易所 room 约 4.94%–4.98%，强平价与目标 P_t 偏差不超过 0.06%。以 `E` 为基准的旧写法有偏差，已改为以 `mark` 和 `equity` 为基准（§23.6.2） |

### 23.14.2 待定（需产品决策或后续实测）

| # | 事项 | 为什么待定 | 需要什么 |
| --- | --- | --- | --- |
| A | `margin_auto_reduce` 默认值 | 已决定默认关；开启时点待定 | §23.11 完成后由产品决策 |
| B | 逐仓 CRITICAL 默认"全平" | 逐仓减仓无效；补保证金接口未实现 | 产品确认"全平"为默认；若要补保证金，需实现 Gate 调整保证金接口并 Testnet 验证 |
| C | 全仓与逐仓同时存在于同一账户 | **已实测并修正**：全仓的可用权益必须扣除逐仓保证金，否则强平价偏乐观约 1.1%（见 §23.2.4）。未覆盖：平掉逐仓腿后对全仓腿的影响（`simulate_remove` 按"浮盈进入 total、不再扣其保证金"处理，尚未用真实平仓核对） | 如需，补一个"平掉逐仓腿后看全仓 room"的探针 |
| F | `liq_guard` 对本地仓位的匹配 | **已实现并实测**：目标是保住账户，所以处置量以**交易所仓位**为准，本地账只是记账。(1) 同一 `symbol + side` 多条本地 OPEN 取数量最大的一条；(2) 本地数量与交易所不一致 / 多条时发 P1 `LIQ_LOCAL_DRIFT`；(3) 计划量超过本地记录时，本地记录全平，不足的部分直接对交易所下 reduce-only 市价单（`client_order_id` 前缀 `t-lqx-`）；(4) 本地完全没有对应 OPEN 仓位时直接对交易所减仓 / 全平，发 P0 `MARGIN_AUTO_REDUCE`（标题注明"本地无对应仓位，已直接在交易所减仓，请核对账目"），返回 `EXCHANGE_DIRECT`。直接下单的部分不写本地订单，由对账同步。Testnet 端到端 E（无本地记录，room 2.9% → 6.01%）、F（本地仅 25%，本地平 214 + 直接平 199，room → 5.91%）均通过 | 对账已核对（读代码 + 单元测试 `_reconciler_syncs_quantity_after_direct_liq_reduce`）：交易所数量变小时对账走 `QTY_SYNC`，把本地数量同步为交易所数量、仓位保持 OPEN、不暂停策略、不发漂移告警；该轮 `drift_count` 会 +1，所以 `reconcile_ok` 在这一轮为 false，下一轮恢复。本地记录已被全平而交易所还有残余时，对账会报 `ORPHAN_POSITION`（P0），`auto_flatten_on_drift` 开启时会把残余也平掉。直接下的单没有本地 `TradeOrder`，成交流水由 `fill_ingest` 按交易所成交补记（未单独核对）。 |
| D | `Q_max` 在风险限额分档变化时是否仍成立 | 单仓、双仓都已验证（见 §23.6.2）。档位表已查明（§23.5 实现说明）：`r_eff = 档位 maintenance_rate + 0.075%`，BTC 第 1 档到 100 万 USDT 名义价值，ETH 20 万；本账户远在第 1 档内，跨档时 `r` 变大这一点只有档位表佐证，**没有用真实跨档仓位验证 Q_max**。`liq_guard` 每轮用交易所返回的 `maintenance_margin` 重算 `r`，减仓后下一轮会按新 `r` 复核，所以跨档不会导致一直算错 | 账户规模远小于第 1 档，实际风险低；有大账户时再补一次跨档实测 |

### 23.14.3 代码与文档缺口（需实现时修正）

| # | 位置 | 现状 | 需要 |
| --- | --- | --- | --- |
| E1 | `pnl.evaluate_margin` | **已实现（2026-12-07）**：`REDUCE` 状态只告警 + 禁开仓，不再触发减仓；减仓改由 `core/liq_guard.py` 按 `min_room` 驱动（独立 5s 循环 `_liq_loop`） | — |
| E2 | `reduce_for_margin` | **已实现**：选仓 `choose_target`、全仓 `plan_cut`（Q_max）、逐仓全平、冷却 30s；`position_closer.reduce_position_market` 按实际成交量记账（E5）。Testnet 端到端 26/26 | 见 §23.14.2 未验证项 |
| E3 | `positions.liq_price` 等字段 | **按"内存快照"实现，不落库**：`liq_guard` 每轮把各仓位的 `liq_price / mark_price / room_pct / level / status` 写入 `bus.liq_positions`，`/api/trading/overview` 的每个持仓带 `liq`，首页"活跃持仓"显示"强平价 / 距离"，顶栏在 WATCH 以上显示"距强平 X%"。不建 `liq_events` / `margin_snapshots` 表的理由：数据每 1–5 秒从交易所重读，落库只会产生没人读的历史；处置动作已有 `MARGIN_AUTO_REDUCE` 等 P0 告警留痕，冷却和幂等不依赖历史（每轮都按交易所当前仓位重算，重启后不会重复减仓超过需要的量） | 需要历史曲线时再加表 |
| E4 | `scripts/verify_gate_fields.py` | 已覆盖 positions 字段，未覆盖 WS positions | 增加 WS 字段检查（`testnet_liq_probe.py` 已有） |
| E5 | `gate_client._live_place_order` / `_live_close` 的成交解析 | **已修复（2026-12-07）**：(1) 空头入场把带符号的 `size`（如 `-1500`）当作成交量，限价单一提交就成交时 `Position.quantity` 会是负数；(2) IOC 订单只看 `status == finished`，`finish_as = ioc` 且 `left > 0` 的部分成交被当成全部成交；(3) 平仓部分成交时调用方仍把本地仓位整体关闭。现统一用 `parse_order_fill`（`size` 取绝对值、按 `left` 算成交量），平仓遇到 IOC 部分成交返回 `ok=False / CLOSE_PARTIAL`，开仓遇到零成交返回 `NO_FILL`。回归测试 `tests/unit/test_order_fill_report.py` | **减仓分支已改**：`reduce_position_market` 用 `filled_quantity` 记账，IOC 部分成交只记成交部分、仓位保持 OPEN、返回失败（单元测试覆盖）。`news_intel/position_actions.reduce_open_positions` 也已改为按 `filled_quantity` 记账：IOC 部分成交（`CLOSE_PARTIAL`）只记成交部分、本地数量只减成交量、进度保持 PENDING，下一轮只补剩余的差额（`test_tier1_safety._reduce_books_partial_fill_and_resumes`）；此前部分成交会被记成失败，而交易所里已经少了一部分，下一轮会按旧的本地数量重算，存在多减的风险。其余整仓平仓路径遇部分成交返回失败，本地仓位保持 OPEN，由对账兜底 |
| E6 | Testnet 探针清理阶段出现过一次 83 张空头残仓（`testnet_qmax_probe.py`） | 未复现：多头 / 空头平仓 1500–4500 张均完全成交，端到端 5 次平仓均 `finish_as=filled / left=0`；原因未明。（端到端早期一次残仓 543 张已查明是测试脚本把上一场景遗留的本地仓位当成目标，与交易所行为无关） | 实现强制处置后，每次平仓后读取交易所仓位核对剩余张数（现有对账可兜底） |
