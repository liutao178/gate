# Gate 实盘上线前检查（LIVE Readiness）

> 把「能不能开实盘」从主观判断变成一份可复核的清单。最近核对：**2026-12-25**（TESTNET · BALANCED 稳健型 · 仅策略 4 运行）。

## 1. 一键预检（只读）

```powershell
cd backend
.\.venv\Scripts\python -m scripts.prelive_check            # 全部检查
.\.venv\Scripts\python -m scripts.prelive_check --offline  # 跳过网络与 Gate Key 探测
```

输出一行 JSON：`{"status": "PASS|WARN|FAIL", "summary": {...}, "items": [...], "facts": {...}}`，有 `FAIL` 时退出码为 1。
脚本**只读**，不改设置、不下单；输出已脱敏，不含任何密钥字段。

| 状态 | 含义 |
|---|---|
| `PASS` | 通过 |
| `WARN` | 需要人工确认，或「切换前才需要处理」（暂停策略、清空持仓） |
| `FAIL` | 阻断上线，必须先修 |

| 检查项 `id` | 内容 | 通过条件 |
|---|---|---|
| `service` | `/health/ready` | boot `READY`、`trading_ready`、`kill_switch=false`、`reconcile.ok`、`gate VERIFIED`、时钟非 `CRITICAL`、feed/orchestrator/reconcile alive、`queue_depth=0` |
| `database` | 数据库 | `integrity_check=ok`、`alembic_version` == 最新 head |
| `strategies_paused` | 切换前暂停策略 | 无 `RUNNING` 策略（WARN = 切 LIVE 前须暂停） |
| `no_open_exposure` / `no_active_stops` / `no_pending_intents` / `no_pending_orders` | 切换前无在途 | 无未平仓持仓、无 ACTIVE 条件单、无非终态意图/订单（WARN = 切 LIVE 前须清空） |
| `risk_settings` | 风控与强平防护 | `margin_auto_reduce`、`liq_auto_lower_leverage`、`protective_order_priority` 开启；强平距离 `watch>warn>critical>flatten>0` 且 `target>warn`；`max_unprotected_ms ≤ 3000`；`0<margin_reduce_ratio≤1`；`0<stop_to_liq_ratio_max<1`；预设档位的日亏/杠杆不超过上限 |
| `backup` | 数据库备份 | `data/backups` 下最新 `gate_ai_trader*.db` 不超过 48 小时且 `integrity=ok` |
| `auto_size_checklist` | 条件单 auto_size 核对 | 6 项全部 `VERIFIED`（清单不持久化，见 G-16） |
| `watchdog_task` | 外部看门狗 | 计划任务里存在运行 `watchdog.ps1` 的任务 |
| `keys` | Gate Key | TESTNET 与 LIVE Key 都能通过只读 `GET /futures/usdt/accounts`，且不含首尾空白字符 |

> 2026-12-25 首次运行：6 PASS / 5 WARN / 1 FAIL。FAIL 是 LIVE Key 含首尾空白且去除后仍 `INVALID_KEY`（需重新粘贴/核对）；WARN 是策略 4 运行中+有持仓（切换前处理）、auto_size 清单未确认、看门狗未注册。

## 2. 切换 LIVE 的代码硬门槛（`app/api/settings.py`）

- `PUT /api/settings` 切 `LIVE` 必须带 `confirm_live: "CONFIRM LIVE"`，否则 400。
- 同一次请求里不能在 `LIVE` 相关时改任何风控字段（`RISK_FIELDS`，409）；要改先退出 LIVE 再单独改。
- 切换前必须满足（否则 409）：无 `RUNNING` 策略、无未平仓持仓、无未完结订单、无未终态意图。
- `LIVE` 和预设风险模式要求：`margin_auto_reduce`、`liq_auto_lower_leverage`、`protective_order_priority`、`min_liq_distance_pct>0`、`0<margin_reduce_ratio≤1`、`0<stop_to_liq_ratio_max<1`、`0<max_unprotected_ms≤3000`、强平距离顺序 `watch>warn>critical>flatten>0` 且 `liq_target>liq_warn`。
- 切换时 `gate_client.health_check` 必须通过（Key 有效、时钟非 `CRITICAL`、`GET /accounts` 成功），否则 400 回滚。
- 切换成功写一条 `CONFIRM_LIVE` 审计；`mock_market` 强制 `false`；切换会清空 `equity_peak_usdt` 重新起算回撤。
- 已有 LIVE 交易记录后禁止更换 LIVE Key / base URL（防串账户）；同一环境不支持热换 Key（先暂停并切 DRY_RUN）。

## 3. 自动备份

```powershell
cd backend
.\.venv\Scripts\python -m scripts.backup_db            # 立即备份一份
.\.venv\Scripts\python -m scripts.backup_db --keep 30  # 并只保留最新 30 份自动备份
```

- 用 `sqlite3.Connection.backup()`（WAL-safe；`shutil.copy2` 会丢 `-wal` 里未合并的写入）。
- 写 `data/backups/gate_ai_trader.auto_<时间>.db`；校验 `integrity_check`、Alembic 版本、核心表行数（不能比实时库多）。
- 只清理自己生成的 `gate_ai_trader.auto_*.db`，不碰手工备份（`pre_*` / `safe_upgrade_*`）。
- 计划任务 `GateAITrader-DailyBackup`：每天 03:30 运行 `python -m scripts.backup_db --keep 30`（工作目录 `backend`）。
- 备份目录含明文密钥（CLAUDE.md §5），不要同步到网盘或公开仓库。

## 4. 24.2 强平防护复测（Testnet，人工执行）

> 以下探针都在 Testnet 开真实仓位（金额小）并在结束时自行平仓；每个都拒绝非 Testnet 主机、不读 LIVE 凭据。
> **跑之前必须停掉 Gate 后端**：运行中的 `liq_guard` 每 5 秒轮询交易所仓位，会看到探针开的 CRITICAL 仓位并抢先自动减仓/全平，
> 导致断言失败（2026-12-25 实测：后端在跑时 `testnet_qmax_probe` 减仓后剩余 521 vs 2102、`liq_guard_e2e` A/B 偏差；停掉后端后全部通过）。
> 步骤：暂停策略 4 → 平掉持仓 → 停 Gate 后端（只停 :8000）→ 跑探针 → 重启后端 → 恢复策略 4。
> 探针会消耗测试网资金（手续费/滑点）：2026-12-25 全套跑完测试账户权益 1969 → 350 USDT（仅 Testnet）。

| 24.2 待验证项 | 脚本 | 验证什么 | 结果（2026-12-25 复测） |
|---|---|---|---|
| `margin_auto_reduce` 自动减仓/全平实际下单路径 | `scripts.testnet_liq_guard_e2e` | A 全仓 CRITICAL→减到 Q_max；B FLATTEN→全平；C 逐仓 CRITICAL→全平；E 无本地行→交易所直减；F 本地量小于交易所→本地平+直减剩余；D auto_reduce 关→只告警 | ✅ 42/42（停后端后） |
| 跨档 `Q_max` | `scripts.testnet_notional_ceiling_probe` + `scripts.testnet_cross_tier_qmax_probe`（TOSHI） | 名义上限/是否够得到档位边界；r_eff 跨档行为；跨档 liq 公式；plan_cut 跨回档位 | ✅ 2/2 + 9/9。BTC 账户上限 119,710 USDT（112.8×），远低于第 1 档 100 万（需 ~9,600 USDT 才跨档）；TOSHI 实测 **Gate 用边际分档计费**（超出部分按下一档费率，r_eff 3.0750%→3.0973%，非整档跳变）；跨档两侧 `cross_liq` 与交易所一致（受 tick 舍入内）；`plan_cut` 减回第 1 档后 r_eff 回到 3.0750% |
| 双仓 `Q_max` / 另一腿强平价 | `scripts.testnet_qmax_multi_probe` | 双全仓下的 Q_max 与另一腿 liq 变化 | ✅ 28/28 |
| 单仓 `Q_max` 公式 | `scripts.testnet_qmax_probe` | 单仓 Q_max 减仓后 room≈5%、强平价≈P_t | ✅ 30/30 |
| 强平价字段 / 逐仓部分平仓 / WS positions 推送字段 | `scripts.testnet_liq_probe` | `liq_price` 字段、逐仓 reduce 后 liq 是否变化、WS positions 字段 | ✅ 13/13。注：WS positions **不含 mark_price**（`liq_guard` 读 REST positions，不依赖它）；position 的 `maintenance_rate` 不是有效费率，`r_eff = maintenance_margin / notional` 才是 |
| 全仓 + 逐仓混合账户 | `scripts.testnet_mixed_margin_probe` | 全仓可用权益需扣除逐仓保证金 | ✅ 10/10 |
| 平逐仓腿后对全仓腿强平价的影响 | `scripts.testnet_mixed_close_probe`（新增） | 真实平掉逐仓腿后，`simulate_remove` 预测 vs 交易所 room | ✅ 12/12：预测 6.3148% vs 实际 6.3175%（差 0.0027pp），平仓后 `cross_liq` 与交易所 0.0000% |
| long 5× 预检组合 | `scripts.testnet_open_check_probe` | 多/空 × 5x/10x/20x 六个组合的预检强平价 | ✅ 30/30，**long 5× 本次已开成并验证**（之前两次未开成） |
| 逐仓空头强平价 | `scripts.testnet_isolated_short_probe` | 逐仓空头公式、平另一腿后不变 | ✅ 12/12 |
| 单仓全仓强平价 | `scripts.testnet_cross_probe` | 全仓 liq 公式、部分减仓后 liq 移动 | ✅ 9/9 |
| 多仓全仓强平价 | `scripts.testnet_multi_cross_probe` | 双全仓公式、平掉一腿后回到单仓公式 | ✅ 9/9 |
| 端到端下单/保护/WS | `scripts.testnet_e2e` | 最小仓位下单→保护→平仓→撤单；WS 订单/成交字段 | ✅ 30/30（停后端后；后端在跑时 27/29，差在 straddle 上行触发单被拒 `AUTO_TRIGGER_PRICE_GREATE_MARK`） |
| `fill_ingest` 对 `t-lqx-` 成交的处理 | 无独立探针（`tests/unit/test_p0_fixes.py` 有部分单测） | 交易所直接成交的补记 | ⚠️ 仍只靠单测，未单独核对 |
| WS 驱动监控 | — | 当前 `_liq_loop` 是 5s 轮询 `liq_guard.evaluate`，不是 WS 驱动 | 现状：轮询（非缺陷） |

## 5. 首次开实盘 runbook

1. 暂停策略 4：`POST /api/strategies/4/toggle`（带 `X-Local-Token`）。
2. 等持仓平掉（或 `POST /api/trading/positions/{id}/close` 手动平仓）。
3. `python -m scripts.prelive_check`：必须没有 FAIL；`strategies_paused` / `no_open_exposure` 等切换前项应为 PASS，其余 WARN 逐条确认。
4. `python -m scripts.backup_db` 做一份最新备份。
5. 在设置页重新粘贴 LIVE Key（无首尾空格），并 `POST /api/settings/test-gate` 确认通过。
6. 切 LIVE：`PUT /api/settings`，body `{"execution_mode": "LIVE", "confirm_live": "CONFIRM LIVE"}`（不能和风控字段同一次请求）。
7. `GET /health/ready` 确认 `execution_mode=LIVE`、boot `READY`、reconcile ok、gate `VERIFIED`。
8. 只启用策略 4（`POST /api/strategies/4/toggle`）；第一次用最小资金。
9. 观察前几笔：保护单是否挂上（`PositionStop` ACTIVE）、无保护窗口、reconcile drift、强平距离告警。
10. 退回：暂停策略 → 平掉持仓 → `PUT /api/settings` `{"execution_mode": "TESTNET"}`（同样要求无持仓/无在途订单）。

紧急情况：`POST /api/trading/kill-switch {"enabled": true}` 立即停开仓并撤入场挂单（不平仓，保护单保留）。

## 6. 仍然存在的已知缺口（不阻塞但要知道）

- **G-16** auto_size 核对不持久化 → 每次上线前人工确认（`prelive_check` 报 WARN）。
- **G-21** 密钥明文入库（已确认的设计决定）→ 备份/同步/截屏风险。
- **G-25** 自动备份由 `scripts/backup_db.py` + `GateAITrader-DailyBackup` 计划任务补上；手动备份仍须 `sqlite3.backup()`。
- **G-27** 内存状态重启即丢（K 线可回填，其余靠对账重建）。
- 读接口未鉴权（G-22 只覆盖写接口）。
- 外部看门狗 `watchdog.ps1` 未注册计划任务 → 后端崩溃后不会自动重启（`prelive_check` 报 WARN）。注册方式：任务计划程序里每分钟运行 `powershell -NoProfile -ExecutionPolicy Bypass -File D:\tao\demos\gate-boot\watchdog.ps1`。
- 新风险模式的 `entry_budget` 会把任何非终态 `trade_orders` 当作在途（fail-closed）→ 出现 `UNKNOWN` 订单会阻塞新开仓，直到对账释放或清理。
- 策略样本仍少（策略 4 共 14 笔平仓；BALANCED 下 0 笔）。

## 7. 命令速查

```powershell
cd backend
.\.venv\Scripts\python -m scripts.prelive_check      # 上线前只读检查
.\.venv\Scripts\python -m scripts.backup_db          # 立即备份
.\.venv\Scripts\python -m scripts.testnet_e2e        # Testnet 端到端（开最小仓并自行清理）
.\.venv\Scripts\python -m scripts.testnet_liq_guard_e2e   # 自动减仓/全平路径
```
