# Gate AI Trader — AI 编码约定

本机单用户量化交易系统。**Gate 通道**（crypto，`backend/`）+ **黄金通道**（MT5，`gold-backend/`）+ 共用前端（`frontend/`）。

这份文件记录**会让代码静默出错**的约定。改代码前请先读一遍对应章节。

> 原则：这个系统管真钱。**不报错的错误比崩溃危险得多。** 下面的条目全是"改了不报错、但结果错了"的类型。

---

## 1. 策略代码有两份副本（最高危）

以下两个文件在 `backend/` 和 `gold-backend/` 下**各有一份，内容逐字节相同**：

```
app/core/indicators.py          # EMA / RSI / ATR / K线转换
app/core/strategy_engine.py     # evaluate_strategy / suggest_stops
```

**修改其中任何一个，必须同步修改另一个。**

只改一边不会报错。它只会让黄金和 Gate 用同一份 `params_json` 算出不同信号——而两个通道跑在不同进程、不同数据库里，没有任何机制会发现这件事。

检查是否同步：

```bash
diff backend/app/core/strategy_engine.py gold-backend/app/core/strategy_engine.py
diff backend/app/core/indicators.py      gold-backend/app/core/indicators.py
```

**为什么是复制而不是共享**：黄金平台没有 REST API，必须通过 `MetaTrader5` 包连本地 MT5 终端，所以两个后端是独立进程、独立 venv。这是执行层的差异，不是策略逻辑的差异——**策略数学本身与市场无关，理论上该共享**。

未来如果要消除重复：抽 `packages/shared/`，两边 `pip install -e`。现在不做，是因为黄金侧还没接行情（`strategy_engine` 在 gold 侧目前零调用点）。等黄金真跑起来再评估。

---

## 2. 盈亏计算必须走 `compute_pnl`

`app/core/pnl.py` 的 `compute_pnl(side, entry_price, exit_price, quantity, multiplier, fee)` 是唯一的权威实现，被 `position_closer.py`、`reconciler.py`、`api/trading.py` 使用。

**新增任何盈亏计算，请调用它，不要手写公式。** 手写的问题：

- 漏 `fee` 参数，且公式一变就分叉——症状是仪表盘浮盈与实际平仓盈亏不一致，**不报错**
- 不做类型归一化，`Decimal` 与 `float` 混算会直接 `TypeError`（`compute_pnl` 内部用 `Decimal(str(...))` 处理了）

未实现盈亏的写法（`fee` 传 0，`exit_price` 传当前 mark）：

```python
upnl = compute_pnl(p.side, p.entry_price, mark, p.quantity, mult)
```

> 历史：`api/trading.py` 曾手写过一遍这个公式，已合并到 `compute_pnl`。若在其他地方再看到手写版本，请同样替换掉。

---

## 3. 加数据库字段要改两处

`app/models.py` 加字段**不会**自动应用到已有数据库——`Base.metadata.create_all` 只建缺失的表，不改已有表。

必须同时在 `app/database.py` 的 `_COLUMN_MIGRATIONS` 列表里加一行：

```python
("表名", "列名", "SQL类型 DEFAULT 默认值"),
```

该列表已有 45 条，靠 `PRAGMA table_info` + `ALTER TABLE ADD COLUMN` 生效。

**局限**：这套手写迁移做不了索引变更、改类型、删列、回滚。如果哪天需要这些，考虑迁 Alembic（现在表结构还不复杂，越晚越贵）。

---

## 4. `bus` 是全局可变单例，测试靠 `reset()` 隔离

`app/core/shared_bus.py` 的 `bus` 是模块级实例，15 个模块级服务单例之一（`gate_client` / `risk_guard` / `reconciler` / `notifier` / `stop_monitor` …）。`RiskGuard` 等热路径直接读全局（如 `risk_guard.py:85` 通过 `get_news_constraints()` 读 `bus.news_intel`）。

**这意味着任何测试写入的状态都会泄给下一个测试。**

### 已有防护

`backend/tests/conftest.py` 里有一个 `autouse` fixture，在每个测试前后调用 `bus.reset()`，把所有字段恢复成启动默认值。所以**新测试默认拿到干净的 `bus`，不需要手动清**。

`bus.reset()` 会把 `event_queue` 换成新实例。这是故意的：`asyncio` 的 Queue / Lock 绑定到第一次 await 它的事件循环，pytest-asyncio 每个测试一个新循环，复用同一个对象会报 `attached to a different loop`。

### 规则

- **`reset()` 只能在测试里调。** 生产代码永远不要调——后台任务（`trading_orchestrator` / `stop_monitor` / `reconciler`）每秒都读 `bus`，中途重置会静默丢掉硬止损、在途事件和 NewsIntel 风控窗口。
- **新增模块级单例时，它也需要一个 `reset()`**，并在 `conftest.py` 里一并重置。目前只覆盖了 `bus`；`gate_client` / `notifier` / `time_sync` 等仍未隔离，如果新测试碰它们，请自行在 fixture 里还原。
- **不要在测试里靠“上一个测试留下的状态”省事。** 那是隐式依赖，换个执行顺序就挂。

回归测试在 `tests/unit/test_shared_bus_reset.py`。

> 历史：曾经 `pytest tests/unit tests/chaos` 会随机 1 failed（`test_duplicate_intent_rejected` 拿到 `NEWS_WINDOW_BLOCK` 而不是 `DUPLICATE_INTENT`，因为 `test_tier1_safety` 往 `bus.news_intel["constraints"]` 推了个 `block_new_entries: True` 没还原）。已由上方的 `autouse` fixture 修掉。

---

## 5. `*_enc` 字段名不副实：实际是明文

`app/models.py` 里 `gate_live_api_secret_enc`、`openai_api_key_enc` 等字段**并没有加密**。

`app/api/settings.py:237` 直接 `setattr(row, dest, data.pop(src))` 写入原文。`config.py` 里定义的 `secrets_master_key` **全项目零引用**。

**不要因为字段名叫 `_enc` 就假设它是加密的。** 也不要向用户声称密钥已加密。

风险边界：本机单用户、只监听 127.0.0.1、SQLite 在本地，所以不是高危漏洞；但备份、截图、本机恶意软件都可能带走明文密钥。

如果要真加密：Fernet + master key 从环境变量或 Windows DPAPI 取。

---

## 6. 结构约束

**共享代码里不许出现市场名词。** 策略层是纯计算（输入 K 线 + 参数，输出信号），不碰网络、DB、平台 API。一旦出现 `if market == "gold"` 这类分支，共享就腐烂了。市场差异应该待在各自的执行层（`gate_client.py` / `mt5_bridge.py`）。

**两个后端的包名都叫 `app`。** `backend/app/` 和 `gold-backend/app/` 靠独立 venv + 各自设 `PYTHONPATH` 隔开。这意味着**永远不能在同一进程里 import 两边**——写跨市场集成测试会撞墙。

**MT5 的 API 全是同步阻塞的。** `MetaTrader5` 包（`initialize` / `copy_rates_from_pos` / `order_send`）没有任何 async 版本。在 `async def` 里直接调用会**卡死整个事件循环**，连带 Gate 通道的心跳、止损监控、对账全部停摆。必须：

```python
rates = await asyncio.to_thread(mt5.copy_rates_from_pos, symbol, tf, 0, 500)
```

现在 `probe_mt5` 只在 settings 端点里调一次，FastAPI 会把同步 `def` 端点丢线程池，所以暂时安全。

**MT5 包是 Windows 独占的**，且要求本地 MT5 终端进程在跑。所以共享层必须保持纯 Python（只依赖 numpy / pandas）。

**MT5 的 K 线格式与 Gate 不同。** `indicators.candles_to_df` 期望 `list[dict]`，字段 `ts / open / high / low / close / volume`。而 `mt5.copy_rates_from_pos()` 返回 numpy structured array，字段是 `time / open / high / low / close / tick_volume / spread / real_volume`。接黄金行情时需要写适配器，**该适配器放在 gold 的执行层，不要放进共享层**。

---

## 7. 不要动的部分

`main.py` 的启动状态机（`BOOTING → CLOCK_SKEW → MARKET_DATA_WARM → RECONCILE_REQUIRED → READY`）、`RiskGuard` 的拦截顺序、`order_intents` 先落库再发单、无保护窗口超时平仓、`stop_monitor` 的双通道止损——这些是资金安全的骨架，不是普通业务逻辑。

修改这些之前，先读 `README.md` 的「资金安全」章节和 `docs/Gate-v1.0.8.md`。**任何让"故障时默认放行"的改动都是错的**，默认必须 fail-closed。

---

## 命令速查

```powershell
# 启动 / 停止（默认后台，日志在 .run\logs\）
.\start-all.ps1
.\stop-all.ps1

# 单独调试
.\start-backend.ps1      # :8000
.\start-gold-backend.ps1 # :8001
.\start-frontend.ps1     # :5173

# 测试（59 passed）
cd backend
.\.venv\Scripts\python -m pytest tests/unit tests/chaos -q
```

健康检查：`http://127.0.0.1:8000/health/ready`（Gate）、`http://127.0.0.1:8001/health/ready`（黄金）

---

## 尚未做（已知欠账）

| 项 | 说明 |
|---|---|
| 无 lint / format | 后端无 ruff/black/mypy，前端无 eslint/prettier |
| 无 CI | 无 `.github/workflows`，检查全靠手动 |
| 无 git hook | `.git/hooks` 只有 sample 模板 |
| 手写迁移 | 见第 3 节，45 条且无法回滚 |
| 策略代码重复 | 见第 1 节 |
| 密钥明文 | 见第 5 节 |
| God Object | `gate_client.py` 1189 行、`trading_orchestrator.py` 1085 行、`event_window.py` 974 行 |
| 前端无状态管理 | 3 个页面 500+ 行，全靠 `useState` |
| 单例只隔离了 `bus` | `gate_client` / `notifier` / `time_sync` 等仍未重置，见第 4 节 |

已修：盈亏公式重复实现（第 2 节）、测试顺序依赖（第 4 节）。
