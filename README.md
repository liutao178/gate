# Gate AI Trader (v1.0.8)

本机单用户、免登录的 Gate 智能体量化交易系统。**单通道统一编排**，经 **`GateClient` 直连 Gate REST（HMAC 签名）+ `gate-ws` 行情 / 私有 WS**（**无 MCP**）。默认 **Dry-Run + Mock 行情**。v1.0.8 在 NewsIntel 上加固（约束合并、开平仓双路径、COOLDOWN 撤单、手动 token、回测窗过滤）。

> **第一优先级**：任何单点故障都不会造成不可控亏损（意图日志、启动对账、无保护窗口、双通道止损、事件窗禁开仓）。  
> 产品需求见 [`Gate-v1.0.8.md`](./Gate-v1.0.8.md)（修复稿；News 专项见 [`docs/NewsIntel-v1.2.md`](./docs/NewsIntel-v1.2.md)）。

## 环境要求（Windows 首选）

- Python 3.13（CI、`backend/.venv`、`gold-backend/.venv` 统一这一个版本；依赖由 `requirements.lock` 锁定）
  核对方式：`backend\.venv\Scripts\python -V`，或看 `.venv\pyvenv.cfg` 里的 `home`。
  注意 `uv python list` 里的 3.14.10 后面写的是 `<download available>`——那是**可下载**的构建，不是本机已装的。
- Node.js 20+（仅前端）

## 一键启动

```powershell
.\start-all.ps1                 # 默认后台启动，不弹多余命令行窗口
.\stop-all.ps1                  # 停止全部
# .\start-all.ps1 -NoGold
# .\start-all.ps1 -SkipInstall
# .\start-all.ps1 -Force         # 先杀端口再启
# .\start-all.ps1 -ShowWindows   # 调试：每个服务单独开窗口
```

> 执行策略为 Restricted 的机器（Windows 默认）直接双击 `start-all.cmd` / `stop-all.cmd` 即可，两个 `.cmd` 只是用 `-ExecutionPolicy Bypass` 包一层，不修改系统设置。

默认无控制台窗口；日志在 `.run\logs\`。单独调试仍可用 `start-backend.ps1` / `start-gold-backend.ps1` / `start-frontend.ps1`。

- 前端：http://127.0.0.1:5173（顶栏切换 **Gate / 黄金**）
- Gate 健康：http://127.0.0.1:8000/health/ready
- 黄金健康：http://127.0.0.1:8001/health/ready
- 可观测性：`/api/metrics/*`（Gate）
- 单实例锁：`%LOCALAPPDATA%\gate-ai-trader\instance.lock`（Gate）· `gold-backend/data/instance.lock`（黄金）
- Watchdog 心跳：`%LOCALAPPDATA%\gate-ai-trader\watchdog.heartbeat`
- SQLite：`backend/data/gate_ai_trader.db`（Gate）· `gold-backend/data/gold_trader.db`（黄金）

### 黄金通道（v0.1）

共用同一前端；后端独立。黄金侧可从 Gate `GET /api/strategies` **导入策略模板**到本地副本，启停互不影响。MT5 连接探测已接；行情/全量下单后续迭代。

### 外部 Watchdog（可选）

```powershell
# 建议用任务计划每 1 分钟执行
.\watchdog.ps1
```

心跳超过 60s 未更新时会重启 **Gate 后端（:8000）**。
心跳只由 Gate 写；黄金通道不写心跳，也不会被它杀掉或拉起 —— 要重启黄金用 ``.\start-all.ps1`` 或 ``.\start-gold-backend.ps1``。

它同时是这个机器上唯一的周期钩子，所以日志卫生也归它：

- 自己的 `watchdog.log` 超 2 MB 就轮转，保留最新 3 份归档；
- `.run\logs\*.log` 超 50 MB 且**没被进程占用**时直接归档；
- 被占用的（正在运行的后端）无法改名或截断（Windows 共享锁），只能靠重启释放——所以超过 50 MB 会触发一次带 30 分钟冷却的重启，重启后再轮转；
- 看门狗重启的后端输出会写回 `.run\logs\gate.{out,err}.log`（以前重启后日志是丢的）。

## 架构要点（v1.0.5）

```
MarketFeed (mock | gate-ws | REST降级) → Strategy → EventQueue → TradingOrchestrator
                                              (AI → RiskGuard → 意图落库 → GateClient)
StopMonitor（WS 行情 + REST 双通道本地止损）
PrivateFeed（私有 WS orders/positions/trades → 事件对账）
Reconciler（启动三方 / 事件 / 60s 周期兜底）
Notifier（toast + webhook + 日报）
TimeSync（时钟偏移 >30s 拒启）
Backtest（与实盘共用 strategy_engine，结果写入 strategy_metrics）
```

## 资金安全

1. **先写意图再发单**（`order_intents`）
2. **启动必须对账通过**才允许开仓
3. **无保护窗口**默认 3s：超时市价平仓
4. 保护单优先 `auto_size=close_long/close_short`
5. 行情过期只停开仓，止损继续

## AI 供应商

| 供应商 | Base URL | 默认模型 |
| --- | --- | --- |
| openai | `https://api.openai.com/v1` | `gpt-4o-mini` |
| deepseek | `https://api.deepseek.com/v1` | `deepseek-reasoner` |

超时默认 8s；连续 3 次失败熔断 5 分钟。无 Key 时 Dry-Run 使用「模拟」研判。

## Gate Key 权限（Live）

创建 API Key 时：

1. **只勾选合约交易**
2. **关闭提现 / 划转**
3. **绑定 IP 白名单**
4. Settings → 测试 Gate：校验合约账户只读 + 时钟偏移

## Live 启用门槛

1. `mock_market=false`
2. 输入 `CONFIRM LIVE`
3. `test-gate` / Ready 通过（连通、时间偏移、Key 权限）
4. 启动对账 `reconcile_ok=true`
5. 测试网回归后再开策略

## 灾难恢复演练（建议每周）

1. Dry-Run 开仓后杀进程 → 重启 → 确认对账与本地止损恢复
2. 断开行情 WS → 30s 内降级 REST，止损仍可触发
3. 手动 Kill Switch → 重启后急停仍生效

## 回测

与实盘共用 `indicators` / `strategy_engine`：`backend/app/backtest/engine.py`。

- API：`POST /api/strategies/{id}/backtest`（结果可落库 `strategy_metrics`）
- 前端策略页：回测按钮 + 最新 PF/回撤展示

## 条件单 auto_size 核对

- `GET /api/trading/auto-size-checklist`
- `POST /api/trading/auto-size-probe`（`dry_run_only=true` 仅预览；Testnet 可真实探测）

## 数据库迁移（Alembic）

表结构由 `backend/alembic/` 管理，应用启动时 `init_db()` 自动升级到 `head`。

```powershell
cd backend

# 改完 app/models.py 后：生成迁移 → 检查 → 应用
.\.venv\Scripts\python -m alembic revision --autogenerate -m "add_xxx_column"
.\.venv\Scripts\python -m alembic upgrade head

# 查看当前版本 / 历史
.\.venv\Scripts\python -m alembic current
.\.venv\Scripts\python -m alembic history --verbose

# 校验模型与数据库是否一致（有漂移则非零退出）
.\.venv\Scripts\python -m alembic check
```

三种库状态都会自动处理：空库直接建、pre-Alembic 老库（有表无 `alembic_version`）自动 stamp baseline 后升级、已纳管的库直接升级。

注意事项：

- `backend/alembic.ini` **只能写纯 ASCII**。Windows 上 Python 用 GBK 读 ini，中文或 `—` 会直接报 `UnicodeDecodeError`。
- 改 `models.py` 忘了建迁移，`pytest` 会失败（`tests/unit/test_alembic_migrations.py` 跑 `alembic check`）。
- SQLite 不支持 `ALTER COLUMN` / `DROP COLUMN`，`env.py` 已开 `render_as_batch=True` 走重建表。

## 混沌测试

```powershell
cd backend
.\.venv\Scripts\python -m pytest tests/chaos tests/unit -q
```

## 依赖

见 `backend/requirements.txt`。不引入 MCP / npx。
