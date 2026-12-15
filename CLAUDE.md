# Gate AI Trader — AI 编码约定

本机单用户量化交易系统。**Gate 通道**（crypto，`backend/`）+ **黄金通道**（MT5，`gold-backend/`）+ 共用前端（`frontend/`）。

这份文件记录**会让代码静默出错**的约定。改代码前请先读一遍对应章节。

> 原则：这个系统管真钱。**不报错的错误比崩溃危险得多。** 下面的条目全是"改了不报错、但结果错了"的类型。

---

## 1. 策略代码有两份副本（最高危）

以下文件在 `backend/` 和 `gold-backend/` 下**各有一份，内容逐字节相同**：

```
app/core/indicators.py          # EMA / RSI / ATR / K线转换
app/core/strategy_engine.py     # evaluate_strategy / suggest_stops
app/core/clock.py               # naive-UTC 时间助手（§3）
```

**修改其中任何一个，必须同步修改另一个。**

只改一边不会报错。它只会让黄金和 Gate 用同一份 `params_json` 算出不同信号——而两个通道跑在不同进程、不同数据库里，没有任何机制会发现这件事。

CI 会对这三个文件跑 `diff -u`（`.github/workflows/ci.yml` 的 “Shared copies must stay identical”）。
新增副本时记得把它加进那个循环——`clock.py` 诞生当天就漏过一次，
而且它当时的两份注释各写了对方的路径，于是两份永不相等。注释也不能自指。

检查是否同步：

```bash
diff backend/app/core/strategy_engine.py gold-backend/app/core/strategy_engine.py
diff backend/app/core/indicators.py      gold-backend/app/core/indicators.py
diff backend/app/core/clock.py           gold-backend/app/core/clock.py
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

## 3. 数据库迁移走 Alembic（已替换手写列表）

`backend/` 的表结构变更统一由 **Alembic** 管理（`backend/alembic/`），原 `app/database.py` 的 45 条 `_COLUMN_MIGRATIONS` 已移除。

### 改 `app/models.py` 后的标准流程

```powershell
cd backend
.\.venv\Scripts\python -m alembic revision --autogenerate -m "简述变更"
# 检查生成的 backend/alembic/versions/*.py，再应用
.\.venv\Scripts\python -m alembic upgrade head
```

应用启动时 `init_db()` 会自动调用 `run_migrations_sync()` 升级到 `head`：

- 新空库 → 直接 `upgrade head`
- 老库（已有 `system_settings` 表、无 `alembic_version`）→ 自动 `stamp 5fad1b19ab96`（baseline）后 `upgrade head`
- 已纳管的库 → `upgrade head`

### 必须注意的两条

- **`backend/alembic.ini` 只能写纯 ASCII。** Windows 上 Python 用 locale（GBK）读 ini 文件，放中文或破折号 `—` 会直接报 `UnicodeDecodeError`。
- **改了 `models.py` 忘了建迁移，pytest 会直接报错。** `tests/unit/test_alembic_migrations.py` 会跑 `alembic check`，有漂移即失败。
- `alembic/env.py` 已开启 `render_as_batch=True`（SQLite 改列类型/删列必须走 batch 重建表）和 `compare_type=True`。

> 历史：原 `_COLUMN_MIGRATIONS` 的 45 条手写 `ALTER TABLE ADD COLUMN` 没带 `NOT NULL`，导致旧库里有 36 个列与 `models.py` 声明不一致。迁移到 Alembic 时已由 revision `9f0f32b973b3`（`enforce_legacy_not_null`）自动回填并收紧。

### 重置交易历史

库里跑脏了（跨环境混数据、测试残留）时：

```powershell
.\stop-all.ps1                                  # 先停后端，避免后台任务中途写入
cd backend
.\.venv\Scripts\python -m scripts.reset_trading_data            # 干跑，先看要删什么
.\.venv\Scripts\python -m scripts.reset_trading_data --yes      # 真删（自动备份）
```

清掉交易历史与 NewsIntel 抓取数据，**保留 API Key、执行模式、阈值、策略定义和新闻日历**。
不要用“删 `.db` 重建”取代它 —— 那会连带丢掉 `system_settings` 里的密钥。

### WAL 模式下不要用复制文件的方式备份

库开了 `journal_mode=WAL`，新数据先进 `-wal` 文件，**只复制 `.db` 会丢掉未合并的写入**（实测：
复制出来的副本可能比实际少一批行）。正确做法：

```python
src = sqlite3.connect(db); dst = sqlite3.connect(backup)
src.backup(dst)          # WAL-safe；shutil.copy2 不安全
dst.close(); src.close()
```

`scripts/reset_trading_data.py` 和之前的备份脚本都用的 `backup()`。

### 所有 `DateTime` 列存 naive UTC，只能用 `app/core/clock.py`

库里每个时间列都是 **naive UTC**（SQLite 没有时区类型），代码之间也直接拿它们相比。这个约定定义在
`app/core/clock.py` 的两个函数上：`utcnow()` / `utcfromtimestamp()`。

- **不要用 `datetime.utcnow()` / `datetime.utcfromtimestamp()`**。3.12 起已弃用（名字看不出是 UTC），
  `ruff` 已开启 `DTZ003` / `DTZ004` 卡住它们。
- **不要改成 aware datetime**。写进去不报错，但 SQLAlchemy 会带偏移量存，之后与历史行比较全错。
  `tests/unit/test_clock.py` 钉住了“naive + UTC”两条。
- 真需要 aware 时间时，在边界处自己用 `datetime.now(timezone.utc)` 转换，不要污染存储层。
- `gold-backend/app/core/clock.py` 是同一份副本（两个包都叫 `app`，无法互相 import）——两份文件必须**逐字节**相同，
  连注释也不能自指（写“the other backend's”而不是写出对方路径），CI 的副本卡口会比对它。

### 测试里警告即错误

`pytest.ini` 的 `filterwarnings = error`。一行全局 `ignore::DeprecationWarning` 曾同时吞掉
`utcnow`、SQLAlchemy / Pydantic 的弃用预告以及 pytest-asyncio 的语义变更警告，而升级前唯一能提前
告警的通道就此失效。依赖自己发出的警告无法就地修复时，加一条带包名和原因的**窄** `ignore`，
不要再加通配类别。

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

## 5. `*_enc` 字段名不副实：**故意**存明文

**这是已确认的设计决定（用户知情），不是 bug，不要去“修”。**

`app/models.py` 里 `gate_live_api_secret_enc`、`openai_api_key_enc` 等字段存的是明文。`app/api/settings.py:244` 直接 `setattr(row, dest, data.pop(src))` 写入原文。

理由：本机单用户、只监听 127.0.0.1、SQLite 在本地、密钥频繁更换。加密不影响更换便利性，但用户判断风险边界可接受。

### 现状约束

- `config.Settings` 里原来的 `secrets_master_key` **已删除**（零引用死代码，且名字误导）。不要加回来，除非真的实现加密。
- `backend/.env.example` 已改为明确说明“明文存储”。
- **不得对外声称密钥已加密。** 字段名里的 `_enc` 是历史遗留，不代表任何加密。
- API 返回给前端的是 mask（`settings.py` 的 `_mask` / `_mask_key`），不会回传明文。密钥也不进日志 / 审计。

### 剩余风险（已知并接受）

备份、网盘同步、屏幕截图、本机恶意软件都可能带走明文密钥。**备份 `backend/data/` 时请意识到里面含 Gate / OpenAI 密钥**。

如果要真加密：Fernet + master key 从环境变量或 Windows DPAPI 取，并在 `settings.py` 写入前加密、`gate_client._credentials()` 读取时解密。

---

## 6. 结构约束

### 后台任务与事件循环

**`GateClient` 的写队列 worker 必须按循环重建。** `ensure_worker()` 曾经用一个布尔标志 `_worker_started` 守卫，导致事件循环一旦更替（测试、重启）worker 已死、标志仍为 True，新请求 `await fut` 永久不返回。现在改为检查 `self._worker_task` 是否 `done()`，并提供 `stop_worker()`；`main.py` 的 shutdown 与 `tests/unit/test_orchestrator_event_flow.py` 都会调它。

**不要裸调 `task.cancel()`。** 它只发出取消请求，任务仍停在 cancelling 状态。把这种任务留给事件循环关闭，在 Windows 上会让进程静默退出（exit 0、无 summary）。用 `await self._drain_task(task)`（见 `trading_orchestrator.py`）。

**`reconciler` 是本地风控状态的权威来源。** `Reconciler._ensure_position_stop()` 会把 `PositionStop.stop_price` 同步回 `Position.stop_loss_price`，并重建 `bus.hard_stops`（`reconciler.py:50/177/451`）。所以直接改这两处得到的偏差会被对账纠正——这是特性不是 bug；写测试时别指望通过改它们来观察行为差异。

### `_handle_event` 的拓扑

这曾经是单函数 658 行的交易主路径，已按阶段拆开（行为不变）：

```
_handle_event (403)       入口：STOP 分流 → 取信号 → 早退分支 → 调用下面两个
  _apply_ai_filter (89)   AI 预算/节流/并发/judge；返回 (proceed, approved, result)
  _execute_entry  (235)   意图落库 → 下单 → 成交/ACK/失败结算
```

`_execute_entry` 用 `_EntryDraft` dataclass，方法开头把字段解包回同名局部变量，所以搬进去的代码和原来逐行一致。**再加阶段时请继续这个写法：只移动，不顺手改逻辑。**

`_handle_event` 剩下的 403 行主体是“早退分支集合”（每条都是写 AuditLog + 收尾 run + commit + return），可继续抽成 `_abort_event(ctx, final_action, ...)`，但优先级不高。

**共享代码里不许出现市场名词。** 策略层是纯计算（输入 K 线 + 参数，输出信号），不碰网络、DB、平台 API。一旦出现 `if market == "gold"` 这类分支，共享就腐烂了。市场差异应该待在各自的执行层（`gate_client.py` / `mt5_bridge.py`）。

**两个后端的包名都叫 `app`。** `backend/app/` 和 `gold-backend/app/` 靠独立 venv + 各自设 `PYTHONPATH` 隔开。这意味着**永远不能在同一进程里 import 两边**——写跨市场集成测试会撞墙。

**两个后端各自持有单实例锁。** `backend/app/main.py` 和 `gold-backend/app/main.py` 在 lifespan 里用 `msvcrt`/`fcntl` 锁住各自的 `instance.lock`（Gate 在 `%LOCALAPPDATA%\gate-ai-trader\`，黄金在 `gold-backend/data/`），拿不到就 `SystemExit(1)`。
黄金接执行层后，双实例 = 两个 MT5 桥 = 重复下单，且两边互不可见，所以这条不能拆。锁文件里的 PID 是上次运行的残留，进程退出即释放。

**`watchdog.ps1` 只能杀 `--port 8000`。** 心跳只由 Gate 写，两条通道的 uvicorn 命令行都是 `-m uvicorn app.main:app`，
只匹配模块名会把黄金一起强杀，而脚本只重启 Gate——黄金就这么永久停摆且没人发现。改这段正则前先想清楚后果。

**运行中的日志文件不能轮转，只能重启后归档。** `Start-Process -RedirectStandardOutput/-Error` 给子进程的是一个
`FileShare.Read` 句柄：外部可以复制（`Copy-Item` 可以），但 `Clear-Content` / `Move-Item` 全部报 IOException。
所以：`.run\logs\*` 的轮转只能发生在没人占用的时候（看门狗的空闲扫描或重启路径）；日志超 50 MB 又改不了名，
就说明它被活进程持有，唯一能回收空间的动作是重启。因此 `watchdog.ps1` 的重启用 **必须带重定向**——
否则后端输出全进一个隐藏控制台，重启之后日志一个字都没有（这就是 `Start-Gate` 存在的原因）。

**启动脚本装 `requirements.lock`，不装 `requirements.txt`。** 后者只是 floor，每次启动都装一遍会让 venv 悄悄升版，
把“CI 与本机同集合”的保证直接废掉。

**MT5 的 API 全是同步阻塞的。** `MetaTrader5` 包（`initialize` / `copy_rates_from_pos` / `order_send`）没有任何 async 版本。在 `async def` 里直接调用会**卡死整个事件循环**，连带 Gate 通道的心跳、止损监控、对账全部停摆。必须：

```python
rates = await asyncio.to_thread(mt5.copy_rates_from_pos, symbol, tf, 0, 500)
```

现在 `probe_mt5` 只在 settings 端点里调一次，FastAPI 会把同步 `def` 端点丢线程池，所以暂时安全。

**MT5 包是 Windows 独占的**，且要求本地 MT5 终端进程在跑。所以共享层必须保持纯 Python（只依赖 numpy / pandas）。

**MT5 的 K 线格式与 Gate 不同。** `indicators.candles_to_df` 期望 `list[dict]`，字段 `ts / open / high / low / close / volume`。而 `mt5.copy_rates_from_pos()` 返回 numpy structured array，字段是 `time / open / high / low / close / tick_volume / spread / real_volume`。接黄金行情时需要写适配器，**该适配器放在 gold 的执行层，不要放进共享层**。

---

### 前端数据获取：优先 SSE，不要新开轮询

仪表盘数据走 `GET /api/stream`（SSE），由 `App.tsx` 的 `Shell` 持有唯一的订阅，通过
`SnapshotContext` 分发给各页面。**不要在页面里再写 `setInterval` 拉 `/api/trading/overview`** ——
这正是之前的问题：`App` 和 `Dashboard` 各自每 5 秒拉一次，叠加起来每 5 秒两次，
Testnet/Live 下每次都带一次签名的 `GET /futures/usdt/accounts`。

关键点：

- 服务端只在 `status_signature()` 变化（kill switch、对账、强平级别、NewsIntel 窗口 …）
  或每 `SNAPSHOT_INTERVAL`（5s）时推一帧，其余时间静默。
- 浏览器 `EventSource` 自带重连，前端不需要重试逻辑。
- **`/api/stream` 只在 Gate 后端（:8000）实现。** 黄金后端（:8001）没有，所以 `App.tsx`
  在 gold 通道下保留轮询；`client.ts` 的 `subscribeSnapshot()` 在非 gate 通道返回空函数。
- 交易所权益在 `app/core/snapshot.py` 里缓存 15 秒（`EQUITY_TTL_SECONDS`）。余额不需要
  5 秒精度，缓存前每个推送周期都是一次签名 REST 调用。
- 页面级数据（如 NewsIntel 的 9 个接口）已在后台标签页暂停轮询，并降到 15 秒。

`build_overview()` / `build_ready()` 同时被 HTTP 端点和 SSE 使用，**改接口字段时只改
`app/core/snapshot.py`**，不要在两处分别改。

**`httpx` 必须显式 `trust_env=False`。** 这台机器上的系统代理（以及形如 `[::1]` 的
`NO_PROXY` 条目）会让 httpx 解析失败，报 `Invalid port: ':1]'`。之前只有
`gold-backend/gate_import.py` 做了防护，导致：

- `time_sync` 静默失效 → 时钟偏移检测形同虚设（切 LIVE 后签名可能超窗）
- `gate_client` 的交易所请求可能被代理接管
- NewsIntel 的 4 个外部数据源全部拿不到数据

现在交易链路（`gate_client` / `time_sync` / `notifier`）与全部新闻适配器
`trust_env=False`。**新增任何出站 HTTP 调用时请照做**，除非你能确定它必须走代理。

> 历史：`adapters/fedwatch` 抓 CME 页面一直 403，根因不是代理——CME 的 Akamai 边缘直接按出口 IP 封禁
> （响应体写明 "This IP address is blocked due to suspected web scraping activity"），换 UA 同样 403。
> 该探针每 15 分钟打一次、且从不产出概率（只上报 `reachable`），等于自己把 IP 送上名单。已移除该适配器
> 与抓取调用；要 FedWatch 数据请走 CME DataMine / 付费 API，或人工录入，不要伪装 UA 绕过。

**同类 403（2026-12-12 实测，不要再试）**：BLS 官方 `bls.ics`（Akamai "robots/bots"）、The Block RSS
（Cloudflare 按 IP）。官方统计局与大媒体都在按出口 IP 封爬虫，加 UA / 换 header 只会让 IP 更快进黑名单。

**非官方镜像要节流**：ForexFactory 周历（`adapters/economic_calendar.py`）开发期连拉 3 次就吃到
HTTP 429。这类源必须"成功后再等 `REFRESH_SEC` 才允许下一次 + 失败指数退避"，否则你会把自己的 IP 打封。

**写 `/api/*` 需要 `X-Local-Token`（G-22）**。中间件是 `app/main.py::_require_local_token`，规则在
`app/core/local_auth.py`：非 GET 的 `/api/*` 一律要令牌（`hmac.compare_digest`），例外是自带鉴权的
`/api/news/webhook/` 与 `/api/news/feed/manual`。令牌首次启动时生成在
`%LOCALAPPDATA%\gate-ai-trader\api.token`，用 `python -m scripts.show_api_token` 查看——**不要把令牌值写进日志**。
GET（含 SSE `/api/stream`）不受限，因为 `EventSource` 不能带请求头。前端 `client.ts` 对非 GET 自动加头，
401 时弹框让人粘贴令牌并重试一次；新增写操作走 `api.post/put/delete`，不要自己 `fetch` 绕过。
自动化脚本调 `/api` 写接口也要带这个头。

## 7. 不要动的部分

`main.py` 的启动状态机（`BOOTING → CLOCK_SKEW → MARKET_DATA_WARM → RECONCILE_REQUIRED → READY`）、`RiskGuard` 的拦截顺序、`order_intents` 先落库再发单、无保护窗口超时平仓、`stop_monitor` 的双通道止损——这些是资金安全的骨架，不是普通业务逻辑。

修改这些之前，先读 `README.md` 的「资金安全」章节和 `docs/Gate-v1.0.8.md`。**任何让"故障时默认放行"的改动都是错的**，默认必须 fail-closed。

---

## 8. 行情只活在内存里：回填与降级的两条硬约束

`bus.klines` 是内存 `deque(maxlen=500)`，不落库。由此有两条约定（设计见
`docs/Gate-v1.0.10-行情可靠性.md`）：

### 新增/修改周期时必须同步 `BACKFILL_TFS`

`market_feed.BACKFILL_TFS` 与 `TF_SECONDS` 是两份列表。往 `TF_SECONDS` 加周期（或把某周期
加进 WS 订阅）而没加进 `BACKFILL_TFS`，该周期重启后就要等 40 根实时 K 线才触发策略：
15m 是 10 小时，1h 是 40 小时，4h 是 160 小时——**都不报错**。

### 降级路径禁止"造"行情

WS 断线走 `_tick_rest`，它只能发布**交易所真实价格**（`meta["raw"]["last_price"]` /
`mark_price`）。两条禁令：

- **不得用缓存价重发**（旧实现 `bus.set_price(last, last)`），否则冻结的行情看起来是新鲜的。
- **不得在降级期间喂 K 线**（旧实现每 0.5s 拿冻结价调 `_update_candle`）。冻结价生成的平线会永久
  留在 `bus.klines` 里，压小 ATR，连带把每根 ATR 止损的距离压到贴身。

### 换行情源时必须清空缓冲

mock ↔ 实盘切换（`PUT /api/settings` 强制 `mock_market=false`，不重启）要走
`MarketFeed._reset_market_buffers()`：500 根仿真 bar 与真实序列混在一起、`_candle_buckets` 残留的
mock OHLC 会让第一个真实 tick 变成一根巨大振幅的 bar（ATR 暴增 → 止损被拉宽）。

回填侧同理：缓冲不足 `NEEDED_BARS` 时允许重建（此时没有策略在读），已就绪时绝不改写历史。

开仓判定必须保持 `open_blocked_stale_market = (价格不新鲜) or (处于 REST 兜底)`：REST 真价只让
止损和仪表盘变准，**不解除开仓禁令**。

### 不得编造 K 线字段

`_update_candle` 只由 tick 驱动，一个 tick 只带价格。成交量必须来自 WS candle（`_apply_candle_volume`），
ticker 路径的 volume 保持 0（“未知”）。旧实现用 `self._rng.gauss` 生成成交量，
这份噪声会进图表和 AI 的 `indicators` 快照。同样：不得用缓存价“刷新”价格时间戳。

开仓一直被拒 `RECONCILE_REQUIRED`（库里有意图卡在 `UNKNOWN`）时：

```powershell
cd backend
.\.venv\Scripts\python -m scripts.clear_unknown_intents          # 只报告：每个意图交易所侧的真实情况
.\.venv\Scripts\python -m scripts.clear_unknown_intents --yes    # 跑一轮对账（按三重确认自动释放）
```

`UNKNOWN` 意图会阻塞**所有**新开仓（`risk_guard` 返 `RECONCILE_REQUIRED`）。判定规则与脚本细节见
`docs/Gate-v1.0.10-行情可靠性.md` §2.6；`--force` 只在确认单没到达交易所时使用。

---

## 9. 文档约定

- **版本化的 PRD 冻结不改**：`docs/Gate-vX.Y.md`、`NewsIntel-vX.Y.md`、`Functional-Spec-vX.Y.md` 是当时的存档，
  不回头改状态；"现在能做什么"一律以 `docs/System-Feature-List.md` 为准。
- **活跃文档不写死测试数量**。这个数字每轮都烂（78 → 107 → 111 → 139），只留命令：
  `python -m pytest tests/unit tests/chaos -q`。带日期的探针结果（如 `19/19`）可以留，它们不会腐烂。
- **`xw.md` 不恢复**。它是早期口播稿，在 `123eae0` 删除；历史文档（Gate-v1.0.7/v1.0.8、NewsIntel-v1.0/v1.1）
  里对它的引用**保持原样**，不要试图“好心”恢复或改写（内容仍可从 `git show 1085492:xw.md` 取回）。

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

# 依赖：requirements.txt 只写 floor，CI 装的是 requirements.lock（按本机已装版本生成）
# 改完 requirements.txt 必须重生成 lock；完整两步命令在 requirements.txt 头注释里
# （需要 `uv` 在 PATH 上；`--no-upgrade` 单跑不能代替第一步，它只复用现有 pin）
cd backend
uv pip compile requirements.txt --universal --python-version 3.13 --no-upgrade -o requirements.lock

# 测试（用例数随改动增长，以输出为准）
cd backend
.\.venv\Scripts\python -m pytest tests/unit tests/chaos -q

# Lint
cd backend
.\.venv\Scripts\python -m ruff check app tests scripts
.\.venv\Scripts\python -m ruff check app tests scripts --fix

# Lint（黄金，配置在 gold-backend/ruff.toml，CI 里是 windows-latest job）
# 黄金 venv 里没装 ruff（它是 CI-only 工具）——借用 Gate venv 的那份，
# ruff 会从被检查文件所在目录找到 gold-backend/ruff.toml。
cd gold-backend
..\backend\.venv\Scripts\python -m ruff check app

cd frontend
npm run lint        # eslint src
npm run typecheck   # tsc -b --noEmit
npm run build
```

健康检查：`http://127.0.0.1:8000/health/ready`（Gate）、`http://127.0.0.1:8001/health/ready`（黄金）

---

## 尚未做（已知欠账）

| 项 | 说明 |
|---|---|
| 无 format | 后端装了 ruff 但不强制 `ruff format`；前端装了 prettier 但未接入 CI |
| 无 git hook | `.git/hooks` 只有 sample 模板；靠 CI 拦 |
| 黄金侧无测试 | CI 只跑 lint + `import app.main` + 建表冒烟；`gold-backend` 没有测试套件（接执行层前应补） |
| lock 无 hash | `requirements.lock` 只锁版本不锁哈希：能防“次版本悄悄变”，不防 PyPI 上的文件被替换 |
| 策略代码重复 | 见第 1 节 |
| 密钥明文 | 见第 5 节（**已确认的设计决定**，不要改） |
| God Object 剓余 | `gate_client.py` 1207 行（7 种职责）、`event_window.py` 974 行；`_execute_entry` 235 行 |
| 前端无状态管理 | 3 个页面 500+ 行，全靠 `useState` |
| 单例只隔离了 `bus` | `gate_client` / `notifier` / `time_sync` 等仍未重置，见第 4 节 |
| 2 个前端 warning | `exhaustive-deps` / `react-refresh`，不阻塞 CI |

已修：盈亏公式重复实现（第 2 节）、测试顺序依赖（第 4 节）、手写列迁移 → Alembic（第 3 节）、误导的加密配置（第 5 节）、`_handle_event` 658 行 → 403 行 + 2 个阶段方法（第 6 节）、`gate_client` worker 无法重建、`unprot_task` 取消不等待（第 6 节）、全新库 WAL 启动失败、ruff / eslint / GitHub Actions CI、黄金侧零 CI 覆盖（现为 windows job）、解释器与依赖漂移（CI 3.11 → 3.13 + `requirements.lock`）、死依赖 `ccxt`（全仓零 import，却带进来 20 个包 / 97MB）、弃用 API 清理（74 处 `utcnow`/`utcfromtimestamp` → `app/core/clock.py`，测试从 832 条警告降到 0）、日志无轮转且看门狗重启后日志丢失。
