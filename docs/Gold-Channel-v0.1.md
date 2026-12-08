# 黄金通道 v0.1

共用前端 + 独立 `gold-backend`（:8001），策略从 Gate 只读导入为本地副本。

## 启动

```powershell
.\start-all.ps1
```

## 架构

- 前端顶栏：`Gate` | `黄金`；API 分别走 `/api`→:8000、`/gold-api`→:8001
- Gate 继续负责加密合约实盘
- 黄金侧本地 SQLite；`source_venue=gate` + `source_strategy_id` 追溯模板
- 导入不复制 Gate 的 `RUNNING`；启停只改黄金库

## 已实现

- 策略列表 / 新建 / 编辑 / 归档 / 启停
- `POST /api/strategies/import-from-gate`、`GET /api/strategies/gate-templates`
- 设置：Gate API 地址、品种映射、MT5 登录、`POST /api/settings/test-mt5`
- 总览 / Kill Switch 骨架（暂停全部 RUNNING）

## 未实现（后续）

- MT5 行情 K 线、编排器、意图下单、SL/TP、对账
- 与 Gate 同级的风控/强平模型（CFD 保证金版）
