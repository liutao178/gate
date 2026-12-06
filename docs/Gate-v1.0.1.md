

# 产品与技术需求文档（PRD）：基于 Gate Local MCP 与 OpenAI 的自动化交易系统

## 1. 项目概述与核心目标

构建一套基于 **OpenAI 大模型 + `gate-local-mcp`（本地 MCP 服务） + Python 后端 + Vite/React 前端** 的全栈自动化量化交易系统。

- **核心定位**：通过“确定性 Python 策略与风控 + OpenAI 智能体定性研判 + `gate-local-mcp` 本地执行”的架构，实现多策略配置管理、实时行情信号计算、硬性风控拦截、全自动交易闭环及可视化监控。

- **架构原则**：

  1. **本地化安全执行**：统一采用 `gate-local-mcp` 在本地服务器通过 `stdio`（标准输入输出）拉起独立子进程运行，`GATE_API_KEY` 与 `GATE_API_SECRET` 仅托管在本地环境变量中，支持按模块裁剪（如 `--modules=spot,futures`）以减少 Token 消耗并隔离权限。

  2. **职责分离**：指标数学计算与风控拦截必须由确定性 Python 代码执行；OpenAI 智能体（使用 Structured Outputs 严格返回 JSON）仅负责行情环境过滤、参数微调与异常归因，严禁模型直接绕过风控下单。

  3. **安全与幂等**：默认开启模拟/干跑模式（`dry_run=True`）；所有实盘委托必须包含服务端止盈止损（TP/SL）与唯一 `client_order_id` 防重入标识。

## 2. 技术栈选型规范

### 2.1 后端技术栈（Python 3.11+ & Node.js Runtime）

- **Web 框架**：FastAPI（提供 RESTful API 与实时状态推送）

- **任务调度**：APScheduler（AsyncIOScheduler，按各策略设定的时间周期独立调度）

- **数据库**：SQLite + SQLAlchemy（异步 `aiosqlite`，零外部依赖，持久化策略配置、订单记录、风控拦截日志与决策快照）

- **MCP 客户端与本地服务**：

  - Python 端使用官方 `mcp` SDK（`mcp.client.stdio.stdio_client` + `ClientSession`）。

  - 底层执行器绑定 **`gate-local-mcp`**（通过 `npx -y gate-local-mcp` 或本地克隆编译后的入口脚本启动，通过进程 `env` 注入 `GATE_API_KEY`、`GATE_API_SECRET` 与 `GATE_MODULES`）。

- **AI 推理 SDK**：官方 `openai` Python SDK（使用 `client.beta.chat.completions.parse` 或 JSON Schema 强制结构化输出）

- **数据处理**：`pandas`、`numpy`

### 2.2 前端技术栈（Node.js 20+）

- **构建与框架**：Vite + React 18 + TypeScript

- **UI 组件库**：Ant Design 5（`antd` + `@ant-design/icons`）

- **图表与可视化**：`lightweight-charts`（K 线与买卖点标记）

- **状态与请求**：Axios

## 3. 系统目录结构规范

请严格按照以下 Monorepo 目录结构生成项目：

Plaintext

```
gate-ai-trader/
├── backend/
│   ├── app/
│   │   ├── main.py                  # FastAPI 入口、生命周期管理、CORS 配置
│   │   ├── config.py                # 全局环境变量（OPENAI_API_KEY, GATE_API_KEY, GATE_LOCAL_MCP_CMD 等）
│   │   ├── database.py              # SQLite 连接与初始化
│   │   ├── models.py                # ORM 数据表（Strategy, TradeOrder, AuditLog, RiskSetting）
│   │   ├── schemas.py               # Pydantic 请求/响应模型与 OpenAI 结构化输出模型
│   │   ├── core/
│   │   │   ├── local_mcp_client.py  # gate-local-mcp 进程拉起、stdio 会话管理、动态工具发现与下单封装
│   │   │   ├── indicators.py        # 确定性技术指标引擎（EMA、ATR、RSI、布林带、网格计算）
│   │   │   ├── strategy_engine.py   # 多策略注册表与信号生成器（趋势/网格/RSI反转/自定义）
│   │   │   ├── openai_agent.py      # OpenAI 智能体研判器（结合指标与市场状态输出 JSON 决策）
│   │   │   ├── risk_guard.py        # 硬编码风控守门员（仓位反算、熔断、冷却、白名单、幂等校验）
│   │   │   └── scheduler.py         # 多策略并发调度器与自动交易闭环执行器
│   │   └── api/
│   │       ├── strategies.py        # 策略 CRUD、启停开关、手动触发单次执行接口
│   │       ├── trading.py           # 持仓查询、订单历史、风控拦截日志、全局急停接口
│   │       └── settings.py          # 全局风控阈值、干跑/实盘切换、gate-local-mcp 与 OpenAI 连通性探测
│   ├── requirements.txt
│   └── .env.example
├── frontend/
│   ├── src/
│   │   ├── api/                     # 封装所有后端接口请求
│   │   ├── components/              # 通用组件（状态标签、JSON 决策查看器、风控报警条）
│   │   ├── pages/
│   │   │   ├── Dashboard.tsx        # 交易总览控制台
│   │   │   ├── StrategyManager.tsx  # 自定义策略管理中心
│   │   │   ├── TradeLogs.tsx        # 订单流水与 AI 决策审计日志
│   │   │   └── SystemSettings.tsx   # 全局风控与 gate-local-mcp / OpenAI 配置页
│   │   ├── App.tsx                  # Ant Design Layout 侧边栏导航框架
│   │   └── main.tsx
│   ├── package.json
│   └── vite.config.ts               # 配置 /api 代理指向后端 8000 端口
└── README.md                        # 一键启动与 gate-local-mcp 环境配置说明
```

## 4. 核心功能模块详细需求

### 4.1 `gate-local-mcp` 本地集成规范（`core/local_mcp_client.py`）

- **启动方式**：支持通过环境变量配置启动命令（默认 `command="npx"`, `args=["-y", "gate-local-mcp"]`，并支持通过参数传入启用模块如 `--modules=spot,futures`，或支持指向本地源码路径 `node /path/to/gate-local-mcp/dist/index.js`）。

- **环境变量隔离**：启动 `StdioServerParameters` 时，动态从系统配置读取 `GATE_API_KEY`、`GATE_API_SECRET`、`GATE_BASE_URL`（支持切换实盘与测试网地址）注入子进程环境。

- **工具动态映射与健康检查**：

  - 提供 `health_check()` 方法：拉起 `gate-local-mcp` 会话后调用 `session.list_tools()`，返回当前挂载的本地 MCP 工具列表、工具数量及进程响应延迟，供前端系统设置页检测使用。

  - 封装标准行情（获取已收盘 K 线）、账户查询（现货/合约余额与持仓）及带止盈止损的下单方法。

### 4.2 多策略引擎与自定义策略管理

系统必须支持**同时运行多个独立策略实例**，每个策略拥有独立的参数、交易对、时间周期和运行状态：

1. **内置策略模板类型（Strategy Type）**：

   - `EMA_PULLBACK`（趋势回调策略）：快慢均线定方向，回踩均线确认突破，ATR 计算动态止损。

   - `RSI_REVERSAL`（震荡超买超卖反转）：结合布林带上下轨与 RSI 阈值，适合震荡行情。

   - `GRID_DYNAMIC`（AI 辅助动态网格）：设定价格区间与网格数，由 OpenAI 判断单边突破风险时自动暂停加仓。

   - `CUSTOM_RULE`（自定义组合策略）：允许用户在前端通过可视化表单配置指标组合条件（例如：`EMA_FAST > EMA_SLOW` AND `RSI < 65` AND `成交量放大倍数 > 1.2`）及自定义给 OpenAI 的补充分析提示词（Custom Prompt）。

2. **策略配置字段**：

   - 基础信息：策略名称、策略类型、交易市场（现货 `spot` / 合约 `futures`）、交易对（如 `BTC_USDT`）、K 线周期（`5m` / `15m` / `1h` / `4h`）。

   - 指标参数（JSON 存储，前端动态表单渲染）：如 `ema_fast`、`ema_slow`、`rsi_period`、`atr_multiplier` 等。

   - 资金与风控覆盖：单笔风险占比、止盈/止损 ATR 倍数、是否启用 OpenAI 二次过滤（开关）。

   - 运行状态：`RUNNING`（自动运行中）、`PAUSED`（已暂停）、`ERROR`（异常挂起）。

### 4.3 自动交易闭环流程（每次定时调度触发）

调度器按策略配置的周期（仅读取**已收盘的完整 K 线**，丢弃最后一根未收盘 K 线）执行以下 6 步流水线：

1. **数据采集**：通过 `GateLocalMCPClient` 拉起本地 `stdio` 会话，获取目标交易对最新 K 线、当前账户可用余额及该策略关联的现有持仓。

2. **指标与信号计算**：调用 `indicators.py` 与 `strategy_engine.py` 计算技术指标，输出初步信号（`LONG` / `SHORT` / `NONE`）。若为 `NONE`，记录心跳日志并结束本轮。

3. **OpenAI 智能体定性研判**：

   - 若策略开启了 AI 过滤，将**指标快照、近期涨跌幅、账户持仓概览及用户的自定义策略 Prompt** 发送给 OpenAI（默认模型 `gpt-4o-mini` 或 `gpt-4o`）。

   - 强制使用 Pydantic Schema 结构化输出：`{ "approve": bool, "confidence": float, "adjusted_sl_atr": float, "adjusted_tp_atr": float, "reasoning": str }`。

   - 若 `approve == False`，记录“AI 过滤拦截”审计日志并结束本轮。

4. **硬编码风控守门员（`RiskGuard`）**：

   - 校验全局紧急停止开关（Kill Switch）是否开启。

   - 校验交易对是否在白名单内。

   - 校验单日累计亏损是否触及熔断线。

   - 校验当前总持仓数是否超过上限、同一交易对是否处于冷却期内。

   - **仓位反算公式**：`安全下单数量 = min((账户权益 * 单笔最大风险比例) / 止损价差, (账户权益 * 单币种最大仓位比例) / 当前价格)`。

   - 任何一项不通过，直接拦截并写入 `AuditLog`（状态为 `RISK_REJECTED`）。

5. **`gate-local-mcp` 下单执行**：

   - 若全局处于 `dry_run=True`（模拟干跑），生成模拟成交单写入数据库，不调用真实下单接口。

   - 若处于实盘模式，生成唯一 `client_order_id`，调用 `gate-local-mcp` 下单工具并同步附带止盈止损价格。

6. **对账与状态更新**：下单后查询订单状态确认是否成交，更新本地策略盈亏统计与最后执行时间。

## 5. 前端页面与交互设计规范（Vite + Ant Design 5）

整体采用 **Ant Design 侧边固定导航栏 + 顶部全局状态栏**。顶部栏必须常驻显示：**当前模式徽标（模拟干跑模式 / 实盘交易模式）**、**`gate-local-mcp` 本地进程连接状态指示灯**、以及红色醒目的 **【一键全局急停（Kill Switch）】** 按钮（点击需二次确认，触发后立即暂停所有运行中策略）。

共需实现以下 **4 个核心页面**：

### 页面 1：交易总览控制台（Dashboard）

- **顶部指标卡片区（4 列 `Statistic` 卡片）**：

  1. 账户总权益（USDT）及今日浮动/已实现盈亏。

  2. 当前运行中策略数 / 总策略数。

  3. 今日自动交易执行次数 & AI/风控拦截次数。

  4. 当前活跃持仓总市值与风险敞口占比进度条（`Progress`）。

- **中部可视化区（左右分栏）**：

  - **左侧（65%）**：策略累计收益曲线图 + 实时行情 K 线图（支持下拉切换币种，并在图表上标记策略历史买卖点）。

  - **右侧（35%）**：**实时决策动态流（Timeline）**，实时滚动展示最近 20 条调度事件（如：“`[14:15] BTC趋势策略触发做多信号 -> OpenAI 研判通过(置信度0.82) -> 风控通过 -> 模拟下单 0.05 BTC`”）。

- **底部列表区**：当前活跃持仓表格（交易对、所属策略、方向、开仓均价、当前价、止盈/止损价、未实现盈亏、操作列【手动市价平仓】）。

### 页面 2：自定义策略管理中心（Strategy Manager）

- **顶部操作区**：搜索框、状态筛选（全部/运行中/已暂停）、**【+ 新建自定义策略】** 主按钮。

- **策略卡片/表格列表**：

  - 展示策略名称、策略类型标签、交易对与周期（如 `ETH_USDT · 15m`）、是否开启 AI 过滤、累计胜率、累计盈亏。

  - **快捷操作**：运行状态 `Switch` 开关（一键启停自动交易）、**【立即试运行一次】** 按钮（手动触发单次信号计算与 AI 研判测试，不等待定时器）、【编辑】、【复制】、【删除】。

- **新建 / 编辑策略抽屉（`Drawer` 或 `Modal` 分步表单）**：

  - **第一步：基础与市场配置**：输入策略名称，选择策略类型（趋势回调 / RSI反转 / 动态网格 / 自定义规则），选择交易对和 K 线周期。

  - **第二步：策略指标参数配置**：根据所选策略类型**动态渲染表单项**（例如选趋势回调时显示快线周期、慢线周期、ATR 倍数；选自定义规则时提供动态条件构建器，支持添加多条 `指标 + 比较符 + 阈值` 规则）。

  - **第三步：AI 提示词与风控覆盖**：开关“启用 OpenAI 智能研判”、自定义补充 Prompt 文本框（如：“当 24h 涨幅超过 10% 时拒绝追多”）、单笔风险比例输入框。

### 页面 3：交易流水与 AI 决策审计（Trade & AI Audit Logs）

- **双 Tab 切换**：

  - **Tab 1：成交与委托记录**：标准 `Table`，支持按策略、交易对、模式（模拟/实盘）筛选，展示时间、策略名、方向、数量、成交均价、止盈止损价、订单状态、已实现盈亏。

  - **Tab 2：AI 研判与风控拦截日志（核心排障页）**：展示每一次信号触发后的完整链路结果（信号方向 -> AI 决策结果 -> 风控检查结果）。点击任意行的 **【查看决策详情】**，弹出 `Modal` 展示当时传给 OpenAI 的完整指标快照 JSON、OpenAI 返回的推理理由（`reasoning`）以及风控拒绝的具体原因。

### 页面 4：系统与全局风控设置（System Settings）

- **交易模式与风控红线表单**：

  - 全局运行模式切换：`Dry-Run 模拟干跑模式` / `Live 实盘模式`（切换至实盘需输入确认文本）。

  - 全局风控阈值：单日最大亏损熔断额（USDT）、最大同时持仓数量、单笔默认最大风险百分比、同币种下单冷却时间（秒）、允许交易的币种白名单（多选 `Select`）。

- **外部连接配置与健康检查**：

  - OpenAI 配置：API Key 输入框（脱敏显示）、Base URL（支持自定义兼容接口）、模型选择（`gpt-4o` / `gpt-4o-mini` / `o3-mini`）、**【测试 OpenAI 连通性】** 按钮。

  - `gate-local-mcp` 配置：本地启动命令配置（如 `npx -y gate-local-mcp`）、启用的 MCP 模块（默认 `spot,futures`）、测试网/实盘切换开关、**【检测 gate-local-mcp 进程与已挂载工具列表】** 按钮（点击后调用后端拉起本地进程并返回已发现的 MCP 工具名称列表与耗时）。

## 6. 给编码智能体的开发执行要求

1. **代码完整性**：不要使用 `# TODO` 省略核心逻辑，所有前后端文件必须完整可运行。

2. **健壮性处理**：

   - 后端启动时若尚未安装 Node.js/npx 或尚未配置 `OPENAI_API_KEY`、`GATE_API_KEY`，服务不应崩溃，而是正常启动 Web 界面并在健康检查接口返回未就绪状态，方便用户在前端页面或 `.env` 中配置后检测。

   - 提供一个内置的 **Mock 行情生成器回退机制**：当 `gate-local-mcp` 尚未配置密钥或处于离线开发测试时，支持开启 `mock_market=True` 生成仿真 K 线数据，确保前端页面、指标计算、OpenAI 研判和风控拦截全链路可以直接跑通演示。

3. **交付物要求**：生成全部代码后，在 `README.md` 中给出清晰的 `gate-local-mcp` 依赖安装说明、后端启动命令（`uvicorn`）与前端启动命令（`npm install && npm run dev`）。
